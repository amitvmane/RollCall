"""
Inline penalty-marking panel — sent after /erc when dues is enabled.

When dues is enabled this panel replaces the separate ghost prompt entirely.
The ditch tier (is_ditch=True) acts as the ghost/no-show marker: applying it
writes the ditch penalty AND records the ghost tracking side-effects
(increment_ghost_count, add_ghost_event). Tapping Done
finalises attendance tracking (decrement_attended for those who showed up).

Drawn in the /dues message (or the game-over reminder), never a new one per
penalty level — with 18 players that filled the screen (owner, 2026-12-27):
  1. Who played, and who has a penalty. Everyone on time: one tap.
  2. "Mark players": everyone once. Pick a penalty at the top, tap the names
     that get it, switch penalty and carry on; a second tap takes it off.
     Only who was IN is listed; "➕ Someone else" brings in anyone else.
  3. "Save" writes them all (+ no-shows), in one post to the group.
  4. "Next: cost" finalises attendance and opens the settle card.

Callback data prefixes (all ≤ 64 bytes):
  pen_e:{rc_id}          — mark players
  pen_t:{rc_id}:{key}    — the penalty next taps give (utils.text.callback_key)
  pen_g:{rc_id}:{idx}    — toggle player at list index
  pen_m:{rc_id}:{page}:{f|p|o} — "Someone else": people who weren't IN; f:
                           they played, no penalty (IN, share the cost), p:
                           played and get the penalty, o: penalty only
  pen_p:{rc_id}:{key}:{f|p|o} — add that person to the list (key = _pick_key)
  pen_a:{rc_id}          — save
  pen_b:{rc_id}          — back, nothing saved
  pen_d:{rc_id}          — done: on to the settle card
"""
import logging
import zlib
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

import db
from db import (
    get_rollcall_in_users, mark_rollcall_absent_done,
)
from bot_state import (
    bot, reply_error, safe_edit_text, safe_edit_markup,
    send_md_fallback, _esc_md, is_chat_admin, markup_sig, _USER_FACING_EXCEPTIONS,
)
from rollcall_manager import manager
from services import dues as dues_svc
from utils.text import callback_key, match_callback_name
import money as _money

# Cap on concurrently tracked panels; oldest evicted first. A panel that was
# never dismissed just expires — tapping it says "run /erc again".
_MAX_SESSIONS = 64
# Telegram refuses a keyboard of more than 100 buttons — the whole panel
# would stop drawing.
_MAX_PLAYER_BUTTONS = 96
_PICK_PAGE = 40


# ── Session state ─────────────────────────────────────────────────────────────

@dataclass
class _PenaltySession:
    chat_id: int
    rollcall_id: int
    title: str
    members: List[dict]       # [{user_id, member_name, _identity}, ...]  index-stable
    ghost_eligible: bool      # True → ditch Apply also writes ghost records
    active_tier: Optional[str] = None
    selections: Dict = field(default_factory=dict)    # tier_name → set of indices
    removals: Dict = field(default_factory=dict)      # tier_name → charged indices unticked
    applied: Dict = field(default_factory=dict)       # tier_name → count applied
    applied_indices: Dict = field(default_factory=dict)  # tier_name → set of applied indices
    ghost_marked: Set = field(default_factory=set)    # user_id (int) or proxy_name (str)
    ghost_finalised: bool = False
    drawn: Optional[tuple] = None   # (text, keyboard) last put on screen — live_sync compares


def _from_ledger(session: "_PenaltySession") -> None:
    """Applied penalties are what the ledger holds for this game, whoever
    charged them — this panel, the web dues card, /mark_penalty. Counting
    only this panel's own taps showed a penalty charged on the web as not
    charged, and let the same player be charged again here."""
    try:
        rows = dues_svc.standing_penalties(session.chat_id, session.rollcall_id)
        where = {_ledger_key(session, m): i for i, m in enumerate(session.members)}
    except Exception:
        logging.exception("penalty panel: ledger read failed (rc=%s)", session.rollcall_id)
        return
    applied, idxs = {}, {}
    for p in rows:
        applied[p["tier"]] = applied.get(p["tier"], 0) + 1
        if p["key"] not in where:
            # Charged without having been IN (added here before, or elsewhere):
            # on the list, so it can be taken off.
            where[p["key"]] = len(session.members)
            session.members.append({
                "user_id": p["user_id"], "member_name": p["member_name"], "was_out": True, "_key": p["key"],
                "_identity": p["user_id"] if p["user_id"] is not None else p["member_name"],
                "label": dues_svc.name_of(session.chat_id, p)})
        idxs.setdefault(p["tier"], set()).add(where[p["key"]])
    session.applied, session.applied_indices = applied, idxs


def _who_played(session: "_PenaltySession") -> None:
    """The players as they are now: someone may have been added here, on the
    card or on the web. Only between marking — ticks go by place in the list."""
    if not session.selections and not session.removals:
        session.members = _members_for_rollcall(session.rollcall_id) or session.members


def _ledger_key(session: "_PenaltySession", m: dict) -> tuple:
    if "_key" not in m:
        m["_key"] = dues_svc.ledger_key(session.chat_id, m["user_id"], m["member_name"])
    return m["_key"]


def _pick_key(m: dict) -> str:
    """Stable callback id for a person in "Add someone" (64-byte limit)."""
    if m["user_id"] is not None:
        return f"u{m['user_id']}"
    return "n%08x" % (zlib.crc32(m["member_name"].casefold().encode()) & 0xFFFFFFFF)


def _pickable(session: "_PenaltySession") -> List[dict]:
    listed = {_ledger_key(session, m) for m in session.members}
    return [m for m in dues_svc.penalty_addable(session.chat_id, session.rollcall_id)
            if _ledger_key(session, m) not in listed]


def tier_view_now(session: "_PenaltySession") -> Tuple[str, InlineKeyboardMarkup]:
    """The tier list as the ledger and the group's tiers stand now."""
    _who_played(session)
    _from_ledger(session)
    return _tier_view(session, db.get_penalty_tiers(session.chat_id))


def _tier_of(session: "_PenaltySession", idx: int) -> Optional[str]:
    """The penalty a player has as the screen stands: ticked just now, or
    charged and not being taken off."""
    for t, sel in session.selections.items():
        if idx in sel:
            return t
    for t, idxs in session.applied_indices.items():
        if idx in idxs and idx not in session.removals.get(t, set()):
            return t
    return None


def _set_tier(session: "_PenaltySession", idx: int, tier_name: Optional[str]) -> None:
    """Give a player this penalty in place of any other (None: no penalty).
    Nothing is written until Save."""
    for sel in session.selections.values():
        sel.discard(idx)
    for t, idxs in session.applied_indices.items():
        if idx in idxs:
            (set.discard if t == tier_name else set.add)(session.removals.setdefault(t, set()), idx)
    if tier_name is not None and idx not in session.applied_indices.get(tier_name, set()):
        session.selections.setdefault(tier_name, set()).add(idx)


def _changed(session: "_PenaltySession") -> Set[int]:
    """Players whose penalty Save would change."""
    out: Set[int] = set()
    for t, idxs in session.selections.items():
        out |= idxs - session.applied_indices.get(t, set())
    for t, idxs in session.removals.items():
        out |= idxs & session.applied_indices.get(t, set())
    return out


def _icon(tier: dict) -> str:
    return "🔴" if tier.get("is_ditch") else "🟡"


# keyed by (chat_id, message_id)
_sessions: Dict[Tuple, _PenaltySession] = {}


# ── Panel builders ────────────────────────────────────────────────────────────

def _tier_view(session: "_PenaltySession", tiers: list) -> Tuple[str, InlineKeyboardMarkup]:
    """Who played and who has a penalty — only the people marked, so a game
    where everyone was on time is one short message and one tap."""
    cid, rc = session.chat_id, session.rollcall_id
    played = [m.get("label") or m["member_name"] for m in session.members if not m.get("was_out")]
    names = ", ".join(played)
    if len(names) > 900:
        names = names[:900].rsplit(",", 1)[0] + " …"
    lines = [f"⚠️ *{_esc_md(session.title)}* — anyone late or a no-show?",
             f"👥 {len(played)} played: {_esc_md(names)}"]
    marked = []
    by_name = {t["name"]: t for t in tiers}
    for name, idxs in session.applied_indices.items():
        if idxs:
            t = by_name.get(name, {})
            amount = f" {_money.fmt(cid, t['amount'])}" if t else ""
            who = ", ".join(session.members[i].get("label") or session.members[i]["member_name"] for i in sorted(idxs))
            marked.append(f"{_icon(t)} *{_esc_md(name)}*{amount}: {_esc_md(who)}")
    if marked:
        lines += [""] + marked
    kb = InlineKeyboardMarkup(row_width=2)
    kb.row(InlineKeyboardButton("✏️ Change" if marked else "✏️ Mark players", callback_data=f"pen_e:{rc}"),
           InlineKeyboardButton("Next: cost ➡" if marked else "✅ All on time", callback_data=f"pen_d:{rc}"))
    kb.row(InlineKeyboardButton("➕ Someone else played", callback_data=f"played_l:{rc}:0:p"))
    kb.row(InlineKeyboardButton("⬅ Dues", callback_data="dueshub:home"))
    return "\n".join(lines), kb


def _pick_view(session: "_PenaltySession", page: int, how: str = "f",
               no_show: bool = False) -> Tuple[str, InlineKeyboardMarkup]:
    """Someone who wasn't IN. Mostly they came along without voting: they
    share the cost and get no penalty unless that is chosen (owner,
    2026-12-30: everyone added here was fined). no_show: that penalty says
    they didn't come, so "played and penalty" isn't offered."""
    how = "o" if no_show and how == "p" else how
    people = _pickable(session)
    pages = max(1, -(-len(people) // _PICK_PAGE))
    page = max(0, min(page, pages - 1))
    rc = session.rollcall_id
    kb = InlineKeyboardMarkup(row_width=2)
    kb.row(*[InlineKeyboardButton(f"{'🔘' if how == k else '⚪'} {label}", callback_data=f"pen_m:{rc}:{page}:{k}")
             for k, label in (("f", "Played"), ("p", "Played + fine"), ("o", "Fine only")) if not (no_show and k == "p")])
    kb.add(*[InlineKeyboardButton(m["label"][:32], callback_data=f"pen_p:{rc}:{_pick_key(m)}:{how}")
             for m in people[page * _PICK_PAGE:(page + 1) * _PICK_PAGE]])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅", callback_data=f"pen_m:{rc}:{page - 1}:{how}"))
    nav.append(InlineKeyboardButton("◀ Back", callback_data=f"pen_m:{rc}:x"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("➡", callback_data=f"pen_m:{rc}:{page + 1}:{how}"))
    kb.row(*nav)
    if not people:
        return "➕ Everyone in the group is already on the list.", kb
    # One line either way, so the names stay where they are.
    return ("➕ *Someone who wasn't IN* — tap a name.\n"
            + {"f": "They share the ground cost. No penalty.",
               "p": "They share the ground cost and get the penalty."}.get(how, "They get the penalty only, no ground cost.")), kb


def name_columns(labels: List[str]) -> int:
    """Three names a row, two when they are long (a phone cuts them off)."""
    return 3 if all(len(x) <= 13 for x in labels) else 2


def _player_view(
    session: "_PenaltySession",
    tier: dict,
    tiers: Optional[list] = None,
) -> Tuple[str, InlineKeyboardMarkup]:
    """Everyone once, on one screen: pick a penalty at the top, tap the names
    that get it, switch penalty and carry on, then one Save."""
    cid, rc, active = session.chat_id, session.rollcall_id, tier["name"]
    tiers = tiers or [tier]
    by_name = {t["name"]: t for t in tiers}
    lines = [f"⚠️ *{_esc_md(session.title)}*",
             f"Tap the names for {_icon(tier)} *{_esc_md(active)}* {_money.fmt(cid, tier['amount'])}."
             " Tap again to take it off."]
    # Always one line, so switching penalty doesn't push the names up or down.
    note = ("Also recorded as a no-show." if tier.get("is_ditch") and session.ghost_eligible else
            "Only charges the penalty, no no-show." if tier.get("is_ditch") else "Only charges the penalty.")
    lines.append(f"_{_esc_md((tier.get('description') or '').strip()[:60] or note)}_"
                 if not tier.get("is_ditch") else f"_{note}_")
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(*[InlineKeyboardButton(
        f"{'▶ ' if t['name'] == active else ''}{_icon(t)} {t['name']} {_money.fmt(cid, t['amount'])}"[:40],
        callback_data=f"pen_t:{rc}:{callback_key(t['name'])}") for t in tiers])
    room = min(_MAX_PLAYER_BUTTONS, 97 - len(tiers))
    if len(session.members) > room:
        lines.append(f"(+{len(session.members) - room} more — /mark\\_penalty <tier> <name>)")
    labels = []
    for idx, m in enumerate(session.members[:room]):
        has = _tier_of(session, idx)
        t = by_name.get(has) or {}
        # Added by hand, not IN: flagged, so nobody is charged by mistake.
        name = (m.get("label") or m["member_name"]) + (" ➕" if m.get("was_out") else "")
        if has is None:
            labels.append(name[:32])
        else:       # the amount first: a long name is what a phone cuts off
            labels.append(f"{_icon(t)}{_money.fmt(cid, t['amount']) if t else ''} {name}"[:32])
    cols = name_columns([m.get("label") or m["member_name"] for m in session.members[:room]])
    buttons = [InlineKeyboardButton(x, callback_data=f"pen_g:{rc}:{i}") for i, x in enumerate(labels)]
    for i in range(0, len(buttons), cols):
        kb.row(*buttons[i:i + cols])
    n = len(_changed(session))
    kb.row(InlineKeyboardButton("➕ Someone else", callback_data=f"pen_m:{rc}:0"),
           InlineKeyboardButton("✖ Don't save" if n else "◀ Back", callback_data=f"pen_b:{rc}"))
    # Always there: a row that came and went moved everything under a finger.
    kb.row(InlineKeyboardButton(f"💾 Save ({n})" if n else "💾 Save", callback_data=f"pen_a:{rc}"))
    return "\n".join(lines), kb


# ── Public API ────────────────────────────────────────────────────────────────

async def send_penalty_panel(
    chat_id: int,
    rollcall_id: int,
    title: str,
    ghost_eligible: bool = False,
    mid: int | None = None,
) -> bool:
    """Send the penalty-marking panel for a just-ended rollcall.

    When ghost_eligible=True the ditch tier also writes ghost tracking records
    and Done finalises attendance (replaces the separate ghost prompt entirely).

    Returns True if the panel actually opened. False means no panel (no tiers
    configured, or nobody to mark) — the caller must continue the settle flow
    itself, since there'll be no pen_d Done tap to hand off from.

    mid — draw it in that message (the settle card's "Edit penalties").
    """
    # The panel lists the session's players and its Done button closes the
    # session's no-show review, so it only ever opens on this chat's own game
    # (the id can reach here from a settle button — see get_rollcall_in_chat).
    if db.get_rollcall_in_chat(rollcall_id, chat_id) is None:
        logging.warning("penalty panel refused: rollcall %s is not chat %s's",
                        rollcall_id, chat_id)
        return False

    tiers = db.get_penalty_tiers(chat_id)
    if not tiers:
        # Dues enabled but no tiers configured. If ghost tracking was expected,
        # fall back to the classic ghost prompt so no data is lost.
        from handlers.ghost import _review_msgs
        if ghost_eligible and not _review_msgs.get((chat_id, rollcall_id)):      # once, not on every visit
            await _send_fallback_ghost_prompt(chat_id, rollcall_id, title)
        try:
            if mid is None:
                await bot.send_message(
                    chat_id,
                    "ℹ️ No penalty tiers set up — skipping penalty marking.\n"
                    "To use it next game: /add_penalty late15 50 mins:15 and "
                    "/add_penalty ditch 100 ditch No-show",
                )
        except Exception:
            logging.exception("Failed to send no-tiers hint")
        return False

    members = _members_for_rollcall(rollcall_id)
    if not members:
        if ghost_eligible:
            mark_rollcall_absent_done(rollcall_id)
        return False

    session = _PenaltySession(
        chat_id=chat_id,
        rollcall_id=rollcall_id,
        title=title,
        members=members,
        ghost_eligible=ghost_eligible,
    )
    text, kb = tier_view_now(session)
    session.drawn = (text, markup_sig(kb))
    from handlers.dues_hub import release
    release(chat_id, mid)
    if mid is not None:
        _sessions[(chat_id, mid)] = session
        await safe_edit_text(chat_id, mid, text, reply_markup=kb, parse_mode="Markdown")
    else:
        sent = await bot.send_message(chat_id, text, parse_mode="Markdown", reply_markup=kb)
        _sessions[(chat_id, sent.message_id)] = session
    while len(_sessions) > _MAX_SESSIONS:
        _sessions.pop(next(iter(_sessions)))
    return True


async def sync_panels(cid: int) -> None:
    """Bring this chat's penalty panels up to date: penalties charged
    elsewhere (web dues card, /mark_penalty, another panel), tiers added or
    removed. A game settled elsewhere closes its panel. Only a panel on its
    tier list, and only when what it shows changed."""
    for (c, mid), session in list(_sessions.items()):
        if c != cid:
            continue
        if db.get_game_closure(session.rollcall_id) is not None:
            _sessions.pop((c, mid), None)
            from handlers.dues_hub import show
            await show(cid, mid, "done", session.rollcall_id)
            continue
        if session.drawn is None:
            continue
        text, kb = tier_view_now(session)
        if (text, markup_sig(kb)) == session.drawn:
            continue
        session.drawn = (text, markup_sig(kb))
        await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")


# ── Callback handler ──────────────────────────────────────────────────────────

@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("pen_"))
async def penalty_panel_callback(call):
    try:
        cid  = call.message.chat.id
        mid  = call.message.message_id
        data = call.data

        # Penalties are financial writes — gate on admin status (same pattern
        # as the end-rollcall button in lifecycle.py). Respects the chat's
        # admin-mode setting like every dues command does.
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(
                call.id, "⛔ Only admins can mark penalties", show_alert=True
            )
            return

        session = _sessions.get((cid, mid))
        if session is None:
            # Forgotten (a restart, or many panels since): the button names
            # its game, so open it again here instead of a dead message.
            part = data.split(":")
            row = db.get_rollcall_in_chat(int(part[1]), cid) if len(part) > 1 and part[1].isdigit() else None
            if row is None or not db.get_or_create_chat(cid).get("dues_enabled"):
                await bot.answer_callback_query(call.id, "This is out of date — open the game again from /dues.")
                return
            await bot.answer_callback_query(call.id, "Reopened — nothing unsaved was kept.")
            from handlers.dues import _begin_settlement, show_settle_confirm
            title = row.get("title") or "<Empty>"
            if db.get_game_closure(row["id"]) is not None or row.get("is_active"):
                await show_settle_confirm(cid, row["id"], title, mid=mid)
            else:
                await _begin_settlement(cid, row["id"], title, mid=mid)
            return

        tiers    = db.get_penalty_tiers(cid)
        tier_map = {t["name"]: t for t in tiers}
        rc       = session.rollcall_id
        if session.active_tier not in tier_map:
            session.active_tier = None        # removed while the panel was open

        def grid():
            return _player_view(session, tier_map[session.active_tier], tiers)

        # ── Mark players: one screen with everyone ───────────────────────────
        if data == f"pen_e:{rc}":
            if not tiers:
                await bot.answer_callback_query(call.id, "No penalties are set up — /add_penalty", show_alert=True)
                return
            session.active_tier = session.active_tier or tiers[0]["name"]
            session.drawn = None          # being marked: live_sync leaves it alone
            _who_played(session)
            _from_ledger(session)
            text, kb = grid()
            await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")
            await bot.answer_callback_query(call.id)

        # ── Which penalty the next taps give ─────────────────────────────────
        elif data.startswith(f"pen_t:{rc}:"):
            # Short key, not the name: callback_data is capped at 64 bytes.
            tier_name = match_callback_name(data[len(f"pen_t:{rc}:"):], tier_map)
            if tier_name is None:
                await bot.answer_callback_query(call.id, "Tier no longer exists.")
                return
            session.active_tier = tier_name
            session.drawn = None          # on a tier's players: live_sync leaves it alone
            _from_ledger(session)
            text, kb = grid()
            await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")
            await bot.answer_callback_query(call.id)

        # ── Add someone who wasn't IN ───────────────────────────────────────
        elif data.startswith((f"pen_m:{rc}:", f"pen_p:{rc}:")):
            if not session.active_tier:
                await bot.answer_callback_query(call.id)
                return
            arg, _, how = data.split(":", 2)[2].partition(":")
            note = None
            no_show = bool(tier_map[session.active_tier].get("is_ditch"))
            how = how or ("p" if data.startswith("pen_p:") else "f")     # "": a button from before a deploy
            if no_show and how == "p":
                how = "o"
            if data.startswith("pen_p:"):
                found = next((m for m in _pickable(session) if _pick_key(m) == arg), None)
                if found is not None and how in ("f", "p"):
                    from services import players
                    try:
                        async with manager.get_chat_write_lock(cid):
                            players.add(cid, rc, call.from_user.id, call.from_user.first_name or "Admin",
                                        user_id=found["user_id"],
                                        guest=None if found["user_id"] is not None else found["member_name"])
                    except _USER_FACING_EXCEPTIONS as exc:
                        await bot.answer_callback_query(call.id, str(exc)[:200], show_alert=True)
                        return
                    found["was_out"] = False
                if found is not None:
                    session.members.append(found)
                    if how == "f":
                        note = f"✅ {found.get('label') or found['member_name']} played: shares the cost, no penalty"
                    else:
                        _set_tier(session, len(session.members) - 1, session.active_tier)
                        note = (f"✅ {found.get('label') or found['member_name']} {'added' if how == 'o' else 'played'}"
                                " — tap Save for the penalty")
                else:
                    note = "Already on the list."
                text, kb = grid()
            elif arg.isdigit():
                text, kb = _pick_view(session, int(arg), how, no_show)
            else:
                text, kb = grid()
            await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")
            await bot.answer_callback_query(call.id, note)

        # ── Toggle player ────────────────────────────────────────────────────
        elif data.startswith(f"pen_g:{rc}:"):
            if not session.active_tier:
                await bot.answer_callback_query(call.id)
                return
            try:
                idx = int(data.split(":")[-1])
            except ValueError:
                await bot.answer_callback_query(call.id)
                return
            if idx < 0 or idx >= len(session.members):
                await bot.answer_callback_query(call.id)
                return
            name, tier = session.members[idx]["member_name"], session.active_tier
            off = _tier_of(session, idx) == tier
            _set_tier(session, idx, None if off else tier)
            await bot.answer_callback_query(call.id, f"◻ {name}: no penalty" if off else f"✅ {name}: {tier}")
            text, kb = grid()
            await safe_edit_markup(cid, mid, kb)

        # ── Save: every penalty ticked or taken off, at once ─────────────────
        elif data == f"pen_a:{rc}":
            if not _changed(session):
                await bot.answer_callback_query(call.id, "Nothing to save yet. Tap the names first.")
                return
            actor      = call.from_user
            actor_name = actor.first_name or actor.username or "Admin"
            # Serialize with /erc, template auto-close, and manual /mark_*
            # commands — same invariant as every chat mutation (CLAUDE.md).
            async with manager.get_chat_write_lock(cid):
                # This game may have been settled another way while this sat
                # open. Penalties are NOT reversed by /cancel_game_dues, so
                # adding one to a settled game would be unreversible — refuse.
                if db.get_game_closure(rc) is not None:
                    await bot.answer_callback_query(
                        call.id,
                        "This game was already settled elsewhere — "
                        "no more penalties can be applied here.",
                        show_alert=True,
                    )
                    return
                # Taken inside the lock, once: a second tap that waited for
                # it finds nothing left to charge.
                _from_ledger(session)
                changed = _changed(session)
                wanted = [(session.members[i], _tier_of(session, i)) for i in sorted(changed)]
                session.selections, session.removals = {}, {}
                res = dues_svc.save_penalties(cid, rc, wanted, actor.id, actor_name)
                for m, _t in wanted:
                    session.ghost_marked.discard(m["_identity"])
                session.ghost_marked |= res["no_shows"]

            errors = error_lines(cid, res["errors"])
            session.active_tier = None
            await post_penalties(cid, rc, res["announcement"])
            if errors:
                await bot.send_message(cid, "⚠️ Some penalties could not be saved:\n" + "\n".join(errors))

            text, kb = tier_view_now(session)
            session.drawn = (text, markup_sig(kb))
            await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")
            await bot.answer_callback_query(call.id, "✅ Saved" if not errors else "Some could not be saved")

        # ── Back to tier list ────────────────────────────────────────────────
        elif data == f"pen_b:{rc}":
            session.active_tier = None
            session.selections, session.removals = {}, {}      # not saved: nothing kept
            text, kb = tier_view_now(session)
            session.drawn = (text, markup_sig(kb))
            await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")
            await bot.answer_callback_query(call.id)

        # ── Done ─────────────────────────────────────────────────────────────
        elif data == f"pen_d:{rc}":
            if session.ghost_eligible and not session.ghost_finalised:
                session.ghost_finalised = True
                async with manager.get_chat_write_lock(cid):
                    # Reviewed meanwhile on the web (or another prompt):
                    # forgiving again would take a second absence off
                    # everyone who turned up.
                    row = db.get_rollcall_in_chat(rc, cid)
                    if row is not None and not row.get("absent_marked"):
                        in_users = get_rollcall_in_users(rc)
                        from handlers.ghost import _decrement_attended
                        _decrement_attended(cid, rc, in_users, session.ghost_marked)
                        mark_rollcall_absent_done(rc)

            title = session.title
            ghosts = set(session.ghost_marked)
            _sessions.pop((cid, mid), None)
            await bot.answer_callback_query(call.id)
            # The opt-in late/no-show tag post — after Done, as in the
            # no-dues review (handlers/ghost._post_late_tags).
            from handlers.ghost import _post_late_tags
            await _post_late_tags(cid, rc, ghosts)
            # Penalty/ghost marking is done — hand off to the financial
            # confirm/subsidy card in the same message (/settle_dues flow).
            from handlers.dues import show_settle_confirm
            await show_settle_confirm(cid, rc, title, mid=mid)

        else:
            await bot.answer_callback_query(call.id)

    except Exception as exc:
        logging.exception("penalty_panel_callback error")
        try:
            await bot.answer_callback_query(call.id, "Error — try /mark_late or /mark_penalty manually.")
        except Exception:
            pass  # already logged above; nothing more useful to do if even the alert fails
        await reply_error(call.message, exc)


# (chat, game) → the penalties post of a game being settled: corrections are
# added to it, not posted again. In memory; after a restart a new one is sent.
_posts: Dict[Tuple, dict] = {}


async def post_penalties(cid: int, rc: int, text: Optional[str]) -> None:
    """One penalties post per game, without a notification — the settled
    game's post is what everyone is told about. Every change stays in it."""
    if not text:
        return
    book = _posts.pop((cid, rc), None)
    if book:
        new = "\n".join(text.split("\n")[1:])          # the title is already there
        whole = f"{book['text']}\n✏️ Changed:\n{new}"
        if len(whole) <= 3500 and await safe_edit_text(cid, book["mid"], whole, parse_mode="Markdown"):
            _posts[(cid, rc)] = {"mid": book["mid"], "text": whole}
            return
    try:
        sent = await send_md_fallback(cid, text, disable_notification=True)
    except Exception:       # saved: never "Error, try /mark_penalty manually"
        logging.exception("penalties saved, not posted (chat=%s): %s", cid, text)
        return
    _posts[(cid, rc)] = {"mid": sent.message_id, "text": text}
    while len(_posts) > _MAX_SESSIONS:
        _posts.pop(next(iter(_posts)))


def error_lines(cid: int, failed: list) -> List[str]:
    from bot_state import _USER_FACING_EXCEPTIONS, _GENERIC_ERROR_MSG
    out = []
    for name, exc in failed:
        if isinstance(exc, _USER_FACING_EXCEPTIONS):
            out.append(f"{name}: {exc}")
        else:
            logging.error("penalty failed for %s (chat=%s)", name, cid, exc_info=exc)
            out.append(f"{name}: {_GENERIC_ERROR_MSG}")
    return out


# ── Helpers ───────────────────────────────────────────────────────────────────

def _members_for_rollcall(rollcall_id: int) -> list:
    """The players who were IN, as [{user_id, member_name, _identity, was_out,
    label}] — nobody else (owner, 2026-12-27: OUT people crowded the list).
    A late drop-out or anyone else is brought in by hand with "➕ Add
    someone" (_pickable), flagged was_out.

    _identity is the value used for ghost tracking: user_id (int) for a real
    user, proxy_name (str) for a guest.
    """
    rows = list(get_rollcall_in_users(rollcall_id))
    chat_id = (db.get_rollcall(rollcall_id) or {}).get("chat_id") or 0
    members = []
    for r in rows:
        guest = r.get("proxy_name")
        ident = guest if guest is not None else r["user_id"]
        name = guest if guest is not None else (r.get("first_name") or str(ident))
        members.append({"user_id": None if guest is not None else ident, "member_name": name,
                        "_identity": ident, "was_out": False})
        members[-1]["label"] = dues_svc.name_of(chat_id, members[-1])
    return members


async def _send_fallback_ghost_prompt(chat_id: int, rollcall_id: int, title: str) -> None:
    """Fallback: dues enabled but no tiers configured. Show classic ghost prompt."""
    from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
    ghost_markup = InlineKeyboardMarkup(row_width=2)
    ghost_markup.add(
        InlineKeyboardButton("👻 Yes, select ghosts", callback_data=f"ghost_yes_{rollcall_id}"),
        InlineKeyboardButton("✅ No, all showed up",  callback_data=f"ghost_no_{rollcall_id}"),
    )
    title_hint = f" '{title}'" if title else ""
    sent = await bot.send_message(chat_id, f"👻 Did anyone ghost{title_hint}?", reply_markup=ghost_markup)
    from handlers.ghost import track_review
    track_review(chat_id, rollcall_id, getattr(sent, "message_id", None))
