"""
Inline penalty-marking panel — sent after /erc when dues is enabled.

When dues is enabled this panel replaces the separate ghost prompt entirely.
The ditch tier (is_ditch=True) acts as the ghost/no-show marker: applying it
writes the ditch penalty AND records the ghost tracking side-effects
(increment_ghost_count, add_ghost_event). Tapping Done
finalises attendance tracking (decrement_attended for those who showed up).

Flow:
  1. Bot sends panel listing all configured penalty tiers.
  2. Admin taps a tier → panel switches to player-checkbox view.
  3. Admin taps players to toggle checked / unchecked. Only who was IN is
     listed; "➕ Add someone" brings in anyone else. Already charged = ticked,
     and unticking takes it off.
  4. Tap "Apply" → penalties written or taken off (+ ghost records if ditch
     tier), panel resets to tier list for the next tier.
  5. Tap "Done" → attendance tracking finalised, panel dismissed.

Callback data prefixes (all ≤ 64 bytes):
  pen_t:{rc_id}:{key}    — select a tier (key = utils.text.callback_key(name))
  pen_g:{rc_id}:{idx}    — toggle player at list index
  pen_m:{rc_id}:{page}   — "Add someone": people who weren't IN
  pen_p:{rc_id}:{key}    — add that person to the list (key = _pick_key)
  pen_a:{rc_id}          — apply current selections
  pen_b:{rc_id}          — back to tier list
  pen_d:{rc_id}          — done / dismiss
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
    send_md_fallback, _esc_md, is_chat_admin, markup_sig,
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
                "_identity": p["user_id"] if p["user_id"] is not None else p["member_name"]})
        idxs.setdefault(p["tier"], set()).add(where[p["key"]])
    session.applied, session.applied_indices = applied, idxs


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
    _from_ledger(session)
    return _tier_view(session, db.get_penalty_tiers(session.chat_id))


def _locked_indices(session: "_PenaltySession", exclude_tier: Optional[str]) -> Set[int]:
    """Indices already selected or applied in a tier other than `exclude_tier`.

    A player can only be pending/applied in one tier at a time — this keeps
    the penalty panel from double-marking the same player across tiers.
    """
    locked: Set[int] = set()
    for t, sel in session.selections.items():
        if t != exclude_tier:
            locked |= sel
    for t, idxs in session.applied_indices.items():
        if t != exclude_tier:
            locked |= idxs
    return locked

# keyed by (chat_id, message_id)
_sessions: Dict[Tuple, _PenaltySession] = {}


# ── Panel builders ────────────────────────────────────────────────────────────

def _tier_view(session: "_PenaltySession", tiers: list) -> Tuple[str, InlineKeyboardMarkup]:
    applied_notes = "".join(
        f"\n  ✅ {_esc_md(name)}: {cnt} marked"
        for name, cnt in session.applied.items() if cnt
    )
    waiting = sum(map(len, session.selections.values())) + sum(map(len, session.removals.values()))
    if waiting:
        applied_notes += f"\n  ☑️ {waiting} ticked but not applied yet"
    has_ditch_tier = any(t.get("is_ditch") for t in tiers)
    if session.ghost_eligible:
        ghost_hint = "\n_Ditch tier also records ghost/no-show._"
    elif has_ditch_tier:
        ghost_hint = (
            "\n_Ghost tracking is off for this group — ditch will still charge the "
            "penalty but won't update ghost stats. Enable with /toggle\\_ghost\\_tracking._"
        )
    else:
        ghost_hint = ""
    text = (
        f"⚠️ *Penalty marking* — _{_esc_md(session.title)}_\n"
        f"Tap a tier to select players:{applied_notes}{ghost_hint}"
    )
    kb = InlineKeyboardMarkup(row_width=1)
    rc = session.rollcall_id
    for t in tiers:
        name     = t["name"]
        amt      = t["amount"]
        is_ditch = bool(t.get("is_ditch"))
        done_cnt = session.applied.get(name, 0)
        badge    = f" ✅{done_cnt}" if done_cnt else ""
        if is_ditch:
            ghost_tag = " (no-show)" if session.ghost_eligible else " (ghost tracking off)"
        else:
            ghost_tag = ""
        label    = f"{'🔴' if is_ditch else '🟡'} {name} {_money.fmt(session.chat_id, amt)}{ghost_tag}{badge}"
        kb.add(InlineKeyboardButton(label, callback_data=f"pen_t:{rc}:{callback_key(name)}"))
    kb.add(InlineKeyboardButton("✅ Done", callback_data=f"pen_d:{rc}"))
    return text, kb


def _pick_view(session: "_PenaltySession", page: int) -> Tuple[str, InlineKeyboardMarkup]:
    people = _pickable(session)
    pages = max(1, -(-len(people) // _PICK_PAGE))
    page = max(0, min(page, pages - 1))
    rc = session.rollcall_id
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(*[InlineKeyboardButton(m["label"][:32], callback_data=f"pen_p:{rc}:{_pick_key(m)}")
             for m in people[page * _PICK_PAGE:(page + 1) * _PICK_PAGE]])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅", callback_data=f"pen_m:{rc}:{page - 1}"))
    nav.append(InlineKeyboardButton("◀ Back", callback_data=f"pen_m:{rc}:x"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("➡", callback_data=f"pen_m:{rc}:{page + 1}"))
    kb.row(*nav)
    if not people:
        return "➕ Everyone in the group is already on the list.", kb
    return ("➕ *Add someone* who wasn't IN — for this penalty list only, "
            "they don't share the ground cost."), kb


def _player_view(
    session: "_PenaltySession",
    tier: dict,
) -> Tuple[str, InlineKeyboardMarkup]:
    tier_name = tier["name"]
    selected  = session.selections.get(tier_name, set())
    rc        = session.rollcall_id
    charged   = session.applied_indices.get(tier_name, set())
    removing  = session.removals.get(tier_name, set()) & charged
    count     = len(selected - charged)
    is_ditch  = bool(tier.get("is_ditch"))

    if is_ditch and session.ghost_eligible:
        ghost_note = "\n_Selecting these players also records them as ghosts._"
    elif is_ditch:
        ghost_note = (
            "\n_Ghost tracking is off — this only charges the penalty, no ghost "
            "stats are recorded. Enable with /toggle\\_ghost\\_tracking._"
        )
    else:
        ghost_note = ""
    if charged:
        ghost_note += "\n💰 = charged. Tap to take it off, then Apply."
    hidden = len(session.members) - _MAX_PLAYER_BUTTONS
    if hidden > 0:
        ghost_note += f"\n(+{hidden} more — /mark\\_penalty <tier> <name>)"
    text = (
        f"⚠️ *{_esc_md(tier_name)}* ({_money.fmt(session.chat_id, tier['amount'])}) — tap to select players\n"
        f"_{_esc_md(tier.get('description') or 'Tap Apply when done.')}_"
        f"{ghost_note}"
    )
    kb = InlineKeyboardMarkup(row_width=3)
    buttons = []
    locked = _locked_indices(session, tier_name)
    for idx, m in enumerate(session.members[:_MAX_PLAYER_BUTTONS]):
        if idx in locked:
            label = f"🔒 {m.get('label') or m['member_name']}"[:32]
            buttons.append(
                InlineKeyboardButton(label, callback_data=f"pen_locked:{rc}:{idx}")
            )
            continue
        if idx in charged:
            check = "◻" if idx in removing else "💰"
        else:
            check = "✅" if idx in selected else "◻"
        # Added by hand, not IN: flagged, so nobody is charged by mistake.
        tag   = " ➕" if m.get("was_out") else ""
        label = f"{check} {m.get('label') or m['member_name']}{tag}"[:32]
        buttons.append(
            InlineKeyboardButton(label, callback_data=f"pen_g:{rc}:{idx}")
        )
    kb.add(*buttons)
    kb.row(InlineKeyboardButton("➕ Add someone", callback_data=f"pen_m:{rc}:0"))

    if removing:
        apply_label = "Apply (" + (f"{count} to add, " if count else "") + f"{len(removing)} to remove)"
    else:
        apply_label = f"Apply ({count} selected)" if count else "Apply"
    kb.row(
        InlineKeyboardButton(apply_label, callback_data=f"pen_a:{rc}"),
        InlineKeyboardButton("◀ Back",    callback_data=f"pen_b:{rc}"),
    )
    return text, kb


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
        if ghost_eligible:
            await _send_fallback_ghost_prompt(chat_id, rollcall_id, title)
        try:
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
    if mid is not None:
        _sessions[(chat_id, mid)] = session
        await safe_edit_text(chat_id, mid, text, parse_mode="Markdown")
        await safe_edit_markup(chat_id, mid, kb)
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
            await safe_edit_text(cid, mid, "✅ This game is settled — its penalties are on the dues card.")
            continue
        if session.drawn is None:
            continue
        text, kb = tier_view_now(session)
        if (text, markup_sig(kb)) == session.drawn:
            continue
        session.drawn = (text, markup_sig(kb))
        await safe_edit_text(cid, mid, text, parse_mode="Markdown")
        await safe_edit_markup(cid, mid, kb)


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
            await bot.answer_callback_query(call.id, "Panel expired — open the game again from /dues.")
            return

        tiers    = db.get_penalty_tiers(cid)
        tier_map = {t["name"]: t for t in tiers}
        rc       = session.rollcall_id
        if session.active_tier not in tier_map:
            session.active_tier = None        # removed while the panel was open

        # ── Select tier ──────────────────────────────────────────────────────
        if data.startswith(f"pen_t:{rc}:"):
            # Short key, not the name: callback_data is capped at 64 bytes.
            tier_name = match_callback_name(data[len(f"pen_t:{rc}:"):], tier_map)
            if tier_name is None:
                await bot.answer_callback_query(call.id, "Tier no longer exists.")
                return
            session.active_tier = tier_name
            session.drawn = None          # on a tier's players: live_sync leaves it alone
            session.selections.setdefault(tier_name, set())
            _from_ledger(session)
            text, kb = _player_view(session, tier_map[tier_name])
            await safe_edit_text(cid, mid, text, parse_mode="Markdown")
            await safe_edit_markup(cid, mid, kb)
            await bot.answer_callback_query(call.id)

        # ── Locked player (already selected/applied in another tier) ────────
        elif data.startswith(f"pen_locked:{rc}:"):
            await bot.answer_callback_query(
                call.id, "Already selected in another tier — deselect there first.", show_alert=True
            )

        # ── Add someone who wasn't IN ───────────────────────────────────────
        elif data.startswith((f"pen_m:{rc}:", f"pen_p:{rc}:")):
            if not session.active_tier:
                await bot.answer_callback_query(call.id)
                return
            arg, note = data.split(":", 2)[2], None
            if data.startswith("pen_p:"):
                found = next((m for m in _pickable(session) if _pick_key(m) == arg), None)
                if found is not None:
                    # Ticked at once: adding them was the point.
                    session.members.append(found)
                    session.selections.setdefault(session.active_tier, set()).add(len(session.members) - 1)
                    note = f"✅ {found['member_name']} added — tap Apply to charge"
                else:
                    note = "Already on the list."
                text, kb = _player_view(session, tier_map[session.active_tier])
            elif arg.isdigit():
                text, kb = _pick_view(session, int(arg))
            else:
                text, kb = _player_view(session, tier_map[session.active_tier])
            await safe_edit_text(cid, mid, text, parse_mode="Markdown")
            await safe_edit_markup(cid, mid, kb)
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
            if idx in _locked_indices(session, session.active_tier):
                await bot.answer_callback_query(
                    call.id, "Already selected in another tier — deselect there first.", show_alert=True
                )
                return
            charged = idx in session.applied_indices.get(session.active_tier, set())
            sel  = (session.removals if charged else session.selections).setdefault(session.active_tier, set())
            name = session.members[idx]["member_name"]
            if idx in sel:
                sel.discard(idx)
                await bot.answer_callback_query(call.id, f"💰 {name} stays charged" if charged else f"◻ {name}")
            else:
                sel.add(idx)
                await bot.answer_callback_query(
                    call.id, f"◻ {name} — Apply takes the charge off" if charged else f"✅ {name}")
            _, kb = _player_view(session, tier_map[session.active_tier])
            await safe_edit_markup(cid, mid, kb)

        # ── Apply ────────────────────────────────────────────────────────────
        elif data == f"pen_a:{rc}":
            tier_name = session.active_tier
            if not tier_name or tier_name not in tier_map:
                await bot.answer_callback_query(call.id)
                return
            indices = session.selections.get(tier_name, set())
            if not indices and not session.removals.get(tier_name):
                await bot.answer_callback_query(call.id, "No players selected.")
                return

            tier       = tier_map[tier_name]
            is_ditch   = bool(tier.get("is_ditch"))
            actor      = call.from_user
            actor_name = actor.first_name or actor.username or "Admin"

            applied_names = []
            removed_names = []
            errors        = []
            # Serialize with /erc, template auto-close, and manual /mark_*
            # commands — same invariant as every chat mutation (CLAUDE.md).
            async with manager.get_chat_write_lock(cid):
                # This game may have been financially closed via a different
                # path (e.g. another admin ran /settle_dues's fast path on it
                # directly) while this panel sat open. Penalty entries are
                # NOT reversed by /cancel_game_dues ("stand independently"),
                # so applying more against an already-closed game would be
                # an orphaned, unreversible write — refuse instead.
                if db.get_game_closure(rc) is not None:
                    await bot.answer_callback_query(
                        call.id,
                        "This game was already financially closed elsewhere — "
                        "no more penalties can be applied here.",
                        show_alert=True,
                    )
                    return
                # Taken inside the lock, once: a second tap that waited for
                # it finds nothing left to charge.
                _from_ledger(session)
                charged = session.applied_indices.get(tier_name, set())
                indices = (session.selections.pop(tier_name, None) or set()) - charged
                removing = (session.removals.pop(tier_name, None) or set()) & charged
                if not indices and not removing:
                    await bot.answer_callback_query(call.id, "Already applied.")
                    return
                order = sorted(indices)
                failed = []
                for i in sorted(removing):
                    m = session.members[i]
                    try:
                        dues_svc.drop_penalty(cid, rc, tier_name, m["user_id"], m["member_name"],
                                              actor.id, actor_name)
                        removed_names.append(m.get("label") or m["member_name"])
                        session.ghost_marked.discard(m["_identity"])
                    except Exception as exc:
                        failed.append((m["member_name"], exc))
                if order:
                    res = dues_svc.charge_tier(
                        cid, rc, tier_name, [session.members[i] for i in order],
                        actor.id, actor_name)
                    applied_names = list(res["names"])
                    failed += res["errors"]
                from bot_state import _USER_FACING_EXCEPTIONS, _GENERIC_ERROR_MSG
                for member_name, exc in failed:
                    if isinstance(exc, _USER_FACING_EXCEPTIONS):
                        errors.append(f"{member_name}: {exc}")
                    else:
                        logging.error("mark_penalty failed for %s (chat=%s tier=%s)",
                                      member_name, cid, tier_name, exc_info=exc)
                        errors.append(f"{member_name}: {_GENERIC_ERROR_MSG}")

                # Ghost tracking side-effects for ditch tier
                if is_ditch and session.ghost_eligible:
                    ghost_identities = {
                        session.members[i]["_identity"]
                        for i in indices
                        if session.members[i]["_identity"] is not None
                    }
                    from handlers.ghost import apply_ghost_marking, _ghost_candidates
                    # Who was IN or dropped out. Someone added who never voted
                    # has no place in this game's record: charged only.
                    rows = _ghost_candidates(rc) if ghost_identities else []
                    ghost_identities &= {r["proxy_name"] if r.get("proxy_name") is not None
                                         else r.get("user_id") for r in rows}
                    if ghost_identities:
                        apply_ghost_marking(cid, rc, ghost_identities, rows)
                        session.ghost_marked.update(ghost_identities)

            count = len(applied_names)
            session.active_tier = None

            if applied_names:
                names_str = ", ".join(_esc_md(n) for n in applied_names)
                ghost_note = " (recorded as ghosts)" if is_ditch and session.ghost_eligible else ""
                await send_md_fallback(
                    cid,
                    f"⚠️ Penalty *{_esc_md(tier_name)}* ({_money.fmt(cid, tier['amount'])}) applied to: {names_str}{ghost_note}",
                )
            if removed_names:
                await send_md_fallback(
                    cid, f"↩️ Penalty *{_esc_md(tier_name)}* taken off: "
                         + ", ".join(_esc_md(n) for n in removed_names))
            if errors:
                await bot.send_message(cid, "⚠️ Some penalties could not be applied:\n" + "\n".join(errors))

            text, kb = tier_view_now(session)
            session.drawn = (text, markup_sig(kb))
            await safe_edit_text(cid, mid, text, parse_mode="Markdown")
            await safe_edit_markup(cid, mid, kb)
            await bot.answer_callback_query(call.id, (
                f"✅ {count} applied" + (f", {len(removed_names)} removed" if removed_names else "")))

        # ── Back to tier list ────────────────────────────────────────────────
        elif data == f"pen_b:{rc}":
            session.active_tier = None
            text, kb = tier_view_now(session)
            session.drawn = (text, markup_sig(kb))
            await safe_edit_text(cid, mid, text, parse_mode="Markdown")
            await safe_edit_markup(cid, mid, kb)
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


# ── Helpers ───────────────────────────────────────────────────────────────────

def _members_for_rollcall(rollcall_id: int) -> list:
    """The players who were IN, as [{user_id, member_name, _identity, was_out,
    label}] — nobody else (owner, 2026-12-27: OUT people crowded the list).
    A late drop-out or anyone else is brought in by hand with "➕ Add
    someone" (_pickable), flagged was_out.

    _identity is the value used for ghost tracking: user_id (int) for a real
    user, proxy_name (str) for a guest.
    """
    from bot_state import namesake_labels
    rows = list(get_rollcall_in_users(rollcall_id))
    # Namesakes told apart on the buttons ("Amit (amit_k)") — same rule
    # as the no-show review (bot_state.namesake_labels).
    labels = namesake_labels(rows)
    members = []
    for r in rows:
        guest = r.get("proxy_name")
        ident = guest if guest is not None else r["user_id"]
        name = guest if guest is not None else (r.get("first_name") or str(ident))
        members.append({"user_id": None if guest is not None else ident, "member_name": name,
                        "_identity": ident, "was_out": False, "label": labels.get(ident) or name})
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
