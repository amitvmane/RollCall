"""
Ghost tracking handlers: /toggle_ghost_tracking, /set_absent_limit, /clear_absent, /mark_absent,
and the ghost_callback_handler (also handles reconf, proxy_add/cancel, delconf, ovrd, mabs).
"""
import asyncio
import html
import logging
from datetime import datetime

from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

from bot_state import (
    bot, _ghost_selections, _ghost_show_out, _pending_reconf, _pending_deletes,
    _pending_overrides, _pending_proxy_add, _log_task_exc, _get_display_name,
    format_mention_with_name,
    _esc_md, get_rc_db_id, _build_ghost_select_keyboard, _fmt_ended_at,
    best_effort, reply_error, safe_edit_text, safe_edit_markup, is_chat_admin,
)
from exceptions import insufficientPermissions, rollCallNotStarted, incorrectParameter, alreadyInList, nameTaken
from functions import admin_rights, roll_call_not_started
from models import User
from rollcall_manager import manager
from db import (
    get_ghost_count, increment_ghost_count, reset_ghost_count, decrement_ghost_count,
    get_ghost_leaderboard, get_ghost_count_by_proxy_name,
    mark_rollcall_absent_done, get_unprocessed_rollcalls, get_rollcall_in_chat,
    add_ghost_event, get_rollcall_in_users, get_rollcall_out_users,
    save_ghost_selections, load_ghost_selections,
    log_admin_action, upsert_chat_member,
    increment_user_stat, increment_rollcall_stat,
)
import chat_outbox
import db
from services import admin as admin_svc
from services import ghost as ghost_svc
from services import voting as voting_svc
from services.common import find_rollcall_index
from utils.text import match_callback_name


def _pending_proxy_name(cid: int, uid: int, token: str):
    """The proxy name a confirm button stands for: the button carries a short
    key (64-byte callback cap), resolved among THIS admin's pending /sif
    confirmations only."""
    return match_callback_name(token, (k[2] for k in list(_pending_proxy_add) if k[0] == cid and k[1] == uid))


def _ts() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


_GHOST_PROMPT = (
    "📋 For each player tap 👻 if they didn't show, or ⏰ if they came late "
    "(one or the other). Everyone else counts as on time. Then tap Done.\n"
    "Someone who dropped to OUT too late to be replaced can be a no-show too — "
    "use the ＋ button to add them."
)


async def _redraw(cid: int, rollcall_id) -> None:
    """Refresh one rollcall's panel, found by id: its number may have changed
    while the messages before this one waited their turn."""
    from handlers.lifecycle import _update_panel
    from services.common import find_rollcall_index
    idx = find_rollcall_index(cid, rollcall_id, manager) if rollcall_id else None
    if idx is not None:
        await best_effort(_update_panel(cid, idx + 1, manager.get_rollcall(cid, idx)), "panel refresh", cid)


def _ghost_candidates(rc_db_id: int) -> list:
    """Everyone who can be marked a ghost for this session — see
    services.ghost.candidates. Kept as a thin alias because the callbacks
    below and the penalty panel both reach for it by this name."""
    return ghost_svc.candidates(rc_db_id)


def apply_ghost_marking(cid: int, rc_db_id: int, selected: set, in_users: list) -> list:
    """Write ghost tracking records for `selected` members and return summary lines.

    Delegates to services.ghost.apply_marking — the same code the web review
    UI calls, so the two can't drift on what marking someone actually costs.
    """
    return ghost_svc.apply_marking(cid, rc_db_id, selected, in_users)


def _decrement_attended(cid: int, rc_db_id: int, in_users: list, selected: set) -> int:
    """Forgive 1 absence for each IN user NOT in the selected-ghosts set.

    Delegates to services.ghost.forgive_attendees; see there for why only IN
    members are ever forgiven.
    """
    n = ghost_svc.forgive_attendees(cid, rc_db_id, in_users, selected)
    if n:
        logging.info(f"[{_ts()}] decrement_attended: cid={cid}, decremented {n} user(s)")
    return n


async def _refuse_recorded(call, rc_db_id: int, ident) -> bool:
    """A player the no-show penalty already recorded for this game stays a
    no-show: their 👻 / ⏰ can't be changed here (services.ghost.recorded)."""
    if ident in ghost_svc.recorded(rc_db_id):
        await bot.answer_callback_query(
            call.id, "Already recorded as a no-show (the no-show penalty was charged).",
            show_alert=True)
        return True
    return False


def _late_summary(rc_db_id: int) -> str:
    """'\n⏰ Late: A, B' for the review's closing message ('' if nobody)."""
    from services import late_arrivals as late_svc
    late = late_svc.late_keys(rc_db_id)
    from bot_state import namesake_labels
    ins = get_rollcall_in_users(rc_db_id)
    labels = namesake_labels(ins)
    names = [labels.get(u.get("proxy_name") if u.get("proxy_name") is not None else u.get("user_id")) or "?"
             for u in ins if late_svc.who_key(u.get("user_id"), u.get("proxy_name")) in late]
    return f"\n⏰ Late: {', '.join(names)}" if names else ""


# After Done, the summary's "Fix late marks" button works for a day (no-show
# marks are final: Done already applied the attendance counters). No notice
# or countdown — it's there if someone wants it. Fixing edits the tag post
# rather than posting again. (cid, rollcall id) → {at, mid, ghosts}.
LATE_FIX_WINDOW_S = 24 * 3600
_late_fix: dict = {}

# Review prompts on screen, (chat, game id) → message ids. A review finished
# somewhere else — the web page, the penalty panel, the 7-day auto-forgive —
# closes them (live_sync.close_finished_reviews), so a prompt is never left
# offering buttons for a game that's done. A prompt that finishes the review
# itself is untracked FIRST, so its own summary is never overwritten.
_review_msgs: dict = {}
_REVIEW_MSGS_MAX = 200
REVIEW_CLOSED_TEXT = "✅ The no-show review for this game is done — its marks are saved."


# Which picker each review message is showing right now: "review" (the
# 👻/⏰ grid) or "fix" (the ✏️ late-mark fixer). A tap redraws its keyboard
# through chat_outbox.coalesce, so a burst of taps draws only the latest
# state (Telegram allows ~20 edits a minute in a group; drawing every tap
# made a quick run queue behind 429s, slower the faster the admin tapped).
# A redraw lands up to PANEL_SETTLE later, so it only draws while the
# message still shows that picker — Done / "All on time" drop the entry
# first, and a late redraw must never put the grid back over the summary.
_live_pickers: dict = {}
_LIVE_PICKERS_MAX = 200


def _picker_open(cid: int, mid, kind: str, force: bool = True) -> None:
    """force=False (a tap's redraw): never re-open a picker that Done closed
    while the tap was in flight — its redraw would put the buttons back
    over the summary. Explicit opens (📝 Mark, ✏️ Fix) pass force=True."""
    if not force and _live_pickers.get((cid, mid)) == "closed":
        return
    _live_pickers.pop((cid, mid), None)
    _live_pickers[(cid, mid)] = kind
    while len(_live_pickers) > _LIVE_PICKERS_MAX:
        _live_pickers.pop(next(iter(_live_pickers)), None)


def _picker_closed(cid: int, mid) -> None:
    # A tombstone, not a pop: a tap still in flight must see "closed".
    _picker_open(cid, mid, "closed")


def _review_markup(cid: int, rc_db_id: int, in_users=None, out_users=None):
    """The review grid as it stands now (selection from memory, else the
    DB copy kept for crash recovery)."""
    key = (cid, rc_db_id)
    if key not in _ghost_selections:
        _ghost_selections[key] = load_ghost_selections(cid, rc_db_id) or set()
    if in_users is None:
        in_users = get_rollcall_in_users(rc_db_id)
    if out_users is None:
        out_users = get_rollcall_out_users(rc_db_id)
    return _build_ghost_select_keyboard(
        rc_db_id, in_users, _ghost_selections[key],
        out_users=out_users, show_out=key in _ghost_show_out)


async def _redraw_picker(cid: int, rc_db_id: int, mid, kind: str,
                         in_users=None, out_users=None) -> None:
    """Redraw a review message's keyboard, coalesced per message. The first
    draw uses the lists the tap already read; a trailing one re-reads.
    Never called under a chat lock."""
    def build(fresh: bool):
        if kind == "review":
            if fresh:
                return _review_markup(cid, rc_db_id)
            return _review_markup(cid, rc_db_id, in_users, out_users)
        return _fix_keyboard(cid, rc_db_id, None if fresh else in_users)

    async def draw(fresh: bool):
        if _live_pickers.get((cid, mid)) != kind:
            return
        if kind == "review":
            row = get_rollcall_in_chat(rc_db_id, cid)
            if row is None or row.get("absent_marked") or row.get("is_cancelled"):
                return
        await safe_edit_markup(cid, mid, reply_markup=build(fresh))

    async def leading():
        await draw(False)

    async def trailing():
        await draw(True)

    # Keyed by picker kind too: the fix picker opens on the same message
    # right after the review's Done, and must not ride the review's redraw.
    await chat_outbox.coalesce(("review", cid, mid, kind), leading, trailing)


def _who_name(u: dict) -> str:
    return u.get("proxy_name") or u.get("first_name") or u.get("username") or str(u.get("user_id"))


def track_review(cid: int, rc_db_id: int, mid) -> None:
    if not mid:
        return
    _review_msgs.setdefault((cid, rc_db_id), set()).add(mid)
    while len(_review_msgs) > _REVIEW_MSGS_MAX:
        _review_msgs.pop(next(iter(_review_msgs)))


def untrack_review(cid: int, rc_db_id: int, mid) -> None:
    mids = _review_msgs.get((cid, rc_db_id))
    if mids is not None:
        mids.discard(mid)
        if not mids:
            _review_msgs.pop((cid, rc_db_id), None)


async def close_finished_reviews(cid: int) -> None:
    """Close this chat's review prompts whose game was reviewed elsewhere."""
    for key in [k for k in list(_review_msgs) if k[0] == cid]:
        row = get_rollcall_in_chat(key[1], cid)
        if row is not None and not (row.get("absent_marked") or row.get("is_cancelled")):
            continue
        for mid in _review_msgs.pop(key, set()):
            await safe_edit_text(cid, mid, REVIEW_CLOSED_TEXT)


def _late_fix_open(cid: int, rc_db_id: int) -> bool:
    entry = _late_fix.get((cid, rc_db_id))
    return bool(entry) and datetime.now().timestamp() - entry["at"] < LATE_FIX_WINDOW_S


def _fix_markup(rc_db_id: int):
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("✏️ Fix late marks", callback_data=f"latefix_o_{rc_db_id}"))
    return kb


async def _post_late_tags(cid: int, rc_db_id: int, ghost_ids: set) -> None:
    """The opt-in tag post (late players and no-shows) — only after Done,
    only when the group turned it on, never in shh mode. Best effort.
    Opens the fix window either way."""
    for key in [k for k, v in _late_fix.items()
                if datetime.now().timestamp() - v["at"] >= LATE_FIX_WINDOW_S]:
        _late_fix.pop(key, None)
    entry = _late_fix.setdefault((cid, rc_db_id), {"mid": None})
    # Plus anyone the no-show penalty already recorded for this game.
    entry.update(at=datetime.now().timestamp(),
                 ghosts=set(ghost_ids) | ghost_svc.recorded(rc_db_id))
    await _send_or_edit_tags(cid, rc_db_id)


_CAPTION_MAX = 1024          # Telegram's limit for a media caption


async def _send_or_edit_tags(cid: int, rc_db_id: int) -> None:
    """Send the tag post, or edit it after a fix. It rides as the caption of
    one random GIF from the owner's list (services/tag_gifs — the same list
    for late players and no-shows);
    a GIF Telegram can't fetch, or a caption over the limit, falls back to a
    plain message, so the post itself is never lost."""
    try:
        if manager.get_shh_mode(cid):
            return
        from services import late_arrivals as late_svc
        entry = _late_fix.get((cid, rc_db_id)) or {"mid": None, "ghosts": set()}
        ghosts = set(entry.get("ghosts") or ())
        row = db.get_rollcall(rc_db_id) or {}
        text = late_svc.tag_post(cid, rc_db_id, row.get("title") or "", ghosts)
        if entry.get("mid"):
            if text is None and late_svc.tagging_on(cid):
                text = f"📋 After '{html.escape(row.get('title') or 'the game')}': nobody late — marks fixed."
            if not text:
                return
            if entry.get("kind") == "caption":
                try:
                    await bot.edit_message_caption(caption=text[:_CAPTION_MAX], chat_id=cid,
                                                   message_id=entry["mid"], parse_mode="HTML")
                except Exception as e:
                    if "not modified" not in str(e).lower():
                        raise
            else:
                await safe_edit_text(cid, entry["mid"], text, parse_mode="HTML")
            return
        if not text:
            return
        # One GIF per post, picked at random from the owner's one list
        # (services/tag_gifs) — for late players and no-shows alike. Only a
        # post that names someone gets here (tag_post returns None otherwise);
        # nothing switched on → text.
        from services import tag_gifs
        gif = tag_gifs.pick()
        if gif and len(text) <= _CAPTION_MAX:
            try:
                sent = await bot.send_animation(cid, gif, caption=text, parse_mode="HTML")
                entry.update(mid=getattr(sent, "message_id", None), kind="caption")
                return
            except Exception:
                logging.warning("tag-post GIF failed for chat %s — sending the tags as text", cid)
        sent = await bot.send_message(cid, text, parse_mode="HTML")
        entry.update(mid=getattr(sent, "message_id", None), kind="text")
    except Exception:
        logging.exception("late tag post failed")


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/toggle_ghost_tracking")
async def toggle_ghost_tracking(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")
        cid = message.chat.id
        parts = message.text.strip().split()
        arg = parts[1].lower() if len(parts) > 1 else None
        if arg in ("true", "on", "1", "enable", "enabled"):
            new_state = True
        elif arg in ("false", "off", "0", "disable", "disabled"):
            new_state = False
        else:
            new_state = not manager.get_ghost_tracking_enabled(cid)
        ghost_svc.toggle_ghost_tracking(cid, new_state, message.from_user.id, message.from_user.first_name)
        if not manager.get_shh_mode(cid):
            await bot.send_message(cid, f"👻 Ghost tracking is now {'ENABLED' if new_state else 'DISABLED'}.")

        rollcalls = manager.get_rollcalls(cid)
        if rollcalls:
            from handlers.lifecycle import _update_panel
            for i, rc in enumerate(rollcalls):
                await _update_panel(cid, i + 1, rc)
    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/late_tags")
async def late_tags_cmd(message):
    """/late_tags [on|off] — the opt-in tag post after the post-game review."""
    try:
        from services import late_arrivals as late_svc
        cid = message.chat.id
        parts = message.text.split()
        if len(parts) < 2:
            state = "on" if late_svc.tagging_on(cid) else "off"
            await bot.send_message(cid, f"⏰ Late tags are {state}. Admins: /late_tags on or /late_tags off")
            return
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")
        choice = parts[1].lower()
        if choice not in ("on", "off"):
            raise incorrectParameter("Use /late_tags on or /late_tags off")
        await bot.send_message(cid, late_svc.set_tagging(
            cid, choice == "on", message.from_user.id, message.from_user.first_name or "Admin"))
    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/set_absent_limit")
async def set_absent_limit(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")
        cid = message.chat.id
        parts = message.text.strip().split()
        if len(parts) < 2:
            await bot.send_message(cid, "Usage: /set_absent_limit <number>\nExample: /set_absent_limit 3")
            return
        try:
            limit = int(parts[1])
            if limit < 1:
                raise ValueError()
        except ValueError:
            await bot.send_message(cid, "⚠️ Please provide a positive integer. Example: /set_absent_limit 3")
            return
        ghost_svc.set_absent_limit(cid, limit, message.from_user.id, message.from_user.first_name)
        if not manager.get_shh_mode(cid):
            await bot.send_message(
                cid,
                f"✅ Ghost limit set to {limit}.\n"
                f"Users who ghost {limit}+ session(s) will be asked to reconfirm their IN vote. 👻"
            )
    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/clear_absent")
async def clear_absent(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")
        cid = message.chat.id
        parts = message.text.strip().split(None, 1)
        if len(parts) < 2:
            await bot.send_message(cid, "Usage: /clear_absent <name>\nExample: /clear_absent John")
            return
        target_name = parts[1].strip()

        record = ghost_svc.find_ghost_record(cid, target_name)
        if not record:
            await bot.send_message(cid, f"⚠️ No ghost record found for '{target_name}'.")
            return

        proxy_name = record.get("proxy_name")
        user_id = record.get("user_id")
        ghost_svc.clear_absent(
            cid,
            message.from_user.id,
            message.from_user.first_name,
            target_user_id=user_id if not proxy_name else None,
            proxy_name=proxy_name,
        )
        display = record.get("user_name") or proxy_name or target_name
        await bot.send_message(cid, f"✅ {display}'s ghost record has been cleared. Fresh start! 👻➡️✅")
    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/mark_absent")
async def mark_absent(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")
        cid = message.chat.id

        if not manager.get_ghost_tracking_enabled(cid):
            await bot.send_message(
                cid,
                "⚠️ Ghost tracking is not enabled for this group.\n"
                "Admin can enable it with /toggle_ghost_tracking"
            )
            return

        sessions = get_unprocessed_rollcalls(cid, days=30)
        if not sessions:
            await bot.send_message(cid, "✅ No sessions need absent marking — you're all caught up!")
            return

        markup = InlineKeyboardMarkup(row_width=1)
        for s in sessions:
            date_str = _fmt_ended_at(s.get('ended_at'))
            title = s.get('title') or "Untitled"
            label = f"📋 {title} — {date_str}"
            markup.add(InlineKeyboardButton(label, callback_data=f"mabs_sel_{s['id']}"))

        await bot.send_message(cid, "Which session do you want to review?", reply_markup=markup)
    except Exception as e:
        await reply_error(message, e)


def _fix_keyboard(cid: int, rc_db_id: int, in_users=None):
    """⏰ toggles for the IN players who weren't no-shows, then Done."""
    from services import late_arrivals as late_svc
    from utils.text import callback_key
    late = late_svc.late_keys(rc_db_id)
    ghosts = (_late_fix.get((cid, rc_db_id)) or {}).get("ghosts") or set()
    from bot_state import namesake_labels
    kb = InlineKeyboardMarkup(row_width=2)
    users = get_rollcall_in_users(rc_db_id) if in_users is None else in_users
    labels = namesake_labels(users)
    for u in users:
        pname = u.get("proxy_name")
        ident = pname if u.get("user_id") is None else u.get("user_id")
        if ident in ghosts:
            continue
        data = (f"latefix_tp_{rc_db_id}_{callback_key(pname)}" if pname is not None
                else f"latefix_t_{rc_db_id}_{u['user_id']}")
        marked = late_svc.who_key(u.get("user_id"), pname) in late
        name = labels.get(ident) or u.get("first_name") or pname or "?"
        kb.row(InlineKeyboardButton(("⏰ " if marked else "") + name, callback_data=f"latefix_i_{rc_db_id}"),
               InlineKeyboardButton("⏰ ✓" if marked else "⏰", callback_data=data))
    kb.add(InlineKeyboardButton("✅ Done", callback_data=f"latefix_d_{rc_db_id}"))
    return kb


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("latefix_"))
async def late_fix_callback(call):
    """Fix late marks for a while after the review's Done (admins only, this
    chat's game only); Done re-renders the summary and edits the tag post."""
    try:
        cid = call.message.chat.id
        data = call.data
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(call.id, "⛔ Only admins can change marks", show_alert=True)
            return
        parts = data.split("_", 3)
        try:
            rc_db_id = int(parts[2])
        except (IndexError, ValueError):
            await bot.answer_callback_query(call.id)
            return
        if get_rollcall_in_chat(rc_db_id, cid) is None:
            await bot.answer_callback_query(call.id, "That session isn't part of this group.", show_alert=True)
            return
        if not _late_fix_open(cid, rc_db_id):
            await bot.answer_callback_query(call.id, "This button has expired.")
            await safe_edit_markup(cid, call.message.message_id, reply_markup=None)
            return
        from services import late_arrivals as late_svc
        kind = parts[1]
        mid = call.message.message_id
        if kind == "o":
            await bot.answer_callback_query(call.id)
            _picker_open(cid, mid, "fix")
            await safe_edit_text(cid, mid,
                                 "✏️ Tap ⏰ to fix who came late, then Done.",
                                 reply_markup=_fix_keyboard(cid, rc_db_id))
            return
        if kind in ("t", "tp"):
            in_users = get_rollcall_in_users(rc_db_id)
            ghosts = (_late_fix.get((cid, rc_db_id)) or {}).get("ghosts") or set()
            if kind == "tp":
                pname = match_callback_name(parts[3], (u["proxy_name"] for u in in_users
                                                        if u.get("proxy_name") is not None))
                uid, ident = None, pname
            else:
                uid = int(parts[3])
                pname = None
                ident = uid if any(u.get("user_id") == uid for u in in_users) else None
            if ident is None or ident in ghosts:
                await bot.answer_callback_query(call.id, "That player can't be marked late here.",
                                                show_alert=True)
                return
            now_late = late_svc.who_key(uid, pname) not in late_svc.late_keys(rc_db_id)
            late_svc.set_late(cid, rc_db_id, user_id=uid, proxy_name=pname,
                              late=now_late, marked_by=call.from_user.id)
            name = next((_who_name(u) for u in in_users
                         if (u.get("proxy_name") if pname is not None else u.get("user_id")) == ident),
                        "")
            await bot.answer_callback_query(
                call.id, (f"⏰ {name} late" if now_late else f"✅ {name} on time").replace("  ", " "))
            _picker_open(cid, mid, "fix", force=False)
            await _redraw_picker(cid, rc_db_id, mid, "fix", in_users=in_users)
            return
        if kind == "i":
            await bot.answer_callback_query(call.id, "Tap ⏰ to mark or unmark them late.")
            return
        if kind == "d":
            _picker_closed(cid, mid)
            await _send_or_edit_tags(cid, rc_db_id)
            await bot.answer_callback_query(call.id, "✅ Fixed")
            await safe_edit_text(cid, call.message.message_id,
                                 "✅ Late marks updated." + _late_summary(rc_db_id),
                                 reply_markup=_fix_markup(rc_db_id))
            return
        await bot.answer_callback_query(call.id)
    except Exception as e:
        logging.exception("late fix callback failed")
        await reply_error(call.message, e)


@bot.callback_query_handler(func=lambda call: call.data and (
    call.data.startswith("ghost_") or call.data.startswith("reconf_") or call.data.startswith("mabs_")
    or call.data.startswith("proxy_add_") or call.data.startswith("proxy_cancel_")
    or call.data.startswith("delconf_")
    or call.data.startswith("ovrd_yes_") or call.data.startswith("ovrd_no_")
))
async def ghost_callback_handler(call):
    try:
        cid = call.message.chat.id
        data = call.data

        # Ghost marking mutates attendance stats and streaks — admin-gate the
        # ghost_* actions (same pattern as the end-rollcall button), and
        # mabs_sel_, the session picker /mark_absent posts: that command is
        # admin-only, but its buttons sit in the group for anyone to tap.
        # Other prefixes this handler serves (reconf_, proxy_add_, …) are
        # user-facing self-service flows and stay open.
        is_review = data.startswith("ghost_") or data.startswith("mabs_sel_")
        # is_chat_admin reuses a "yes" for a minute, so a run of taps
        # through the review doesn't wait on Telegram before each one.
        if is_review and not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(
                call.id, "⛔ Only admins can mark ghosts", show_alert=True
            )
            return

        if is_review:
            # The session id comes from the button, and Telegram does not
            # check callback data against the buttons that were posted — a
            # modified client can send any id from a group of its own. Only
            # ever review a session that belongs to THIS chat: otherwise an
            # admin of one group could list another group's players and
            # close or rewrite its no-show review (see get_rollcall_in_chat).
            try:
                rc_ref = int(data.split("_")[2])
            except (IndexError, ValueError):
                await bot.answer_callback_query(call.id, "Unknown ghost action")
                return
            rc_row = get_rollcall_in_chat(rc_ref, cid)
            if rc_row is None:
                await bot.answer_callback_query(
                    call.id, "That session isn't part of this group.", show_alert=True)
                return
            if data.startswith(("ghost_no_", "ghost_done_")):
                untrack_review(cid, rc_ref, call.message.message_id)   # it closes itself
            elif not data.startswith("mabs_sel_") or not rc_row.get("absent_marked"):
                track_review(cid, rc_ref, call.message.message_id)
            # A cancelled game has no no-shows. /mark_absent no longer lists
            # one, but a prompt posted before the cancel keeps its buttons —
            # and "No, all showed up" would forgive absences for a game
            # nobody played.
            if rc_row.get("is_cancelled"):
                untrack_review(cid, rc_row["id"], call.message.message_id)
                mark_rollcall_absent_done(rc_row["id"])
                await bot.answer_callback_query(call.id, "That game was cancelled — nothing to review.")
                await safe_edit_text(cid, call.message.message_id,
                                     "🚫 This game was cancelled — no no-shows to review.")
                return
            # One review per session. A second prompt for the same game can
            # be on screen (the end-of-game prompt plus /mark_absent), and
            # an unanswered one outlives the auto-forgive sweep — answering
            # it again would count every no-show and every forgiveness twice.
            if rc_row.get("absent_marked"):
                untrack_review(cid, rc_row["id"], call.message.message_id)
                await bot.answer_callback_query(call.id, "This session was already reviewed.")
                await safe_edit_text(cid, call.message.message_id,
                                     "✅ This session has already been reviewed.")
                return

        # ── ghost_info — a name button: it shows the mark, the buttons set it
        if data.startswith("ghost_info_"):
            await bot.answer_callback_query(
                call.id, "Tap 👻 if they didn't show, or ⏰ if they came late.")
            return

        mid = call.message.message_id

        # ── ghost_no ─────────────────────────────────────────────────────────
        if data.startswith("ghost_no_"):
            rc_db_id = int(data.split("_", 2)[2])
            _picker_closed(cid, mid)
            mark_rollcall_absent_done(rc_db_id)
            _ghost_selections.pop((cid, rc_db_id), None)
            # Everyone IN attended → forgive 1 absence each.
            _decrement_attended(cid, rc_db_id, get_rollcall_in_users(rc_db_id), set())
            await bot.answer_callback_query(call.id, "✅ Got it!")
            await safe_edit_text(cid, mid, "✅ Everyone on time — no late arrivals, no no-shows. Great session! 🎉")
            return

        # ── ghost_yes ────────────────────────────────────────────────────────
        if data.startswith("ghost_yes_"):
            rc_db_id = int(data.split("_", 2)[2])
            in_users = get_rollcall_in_users(rc_db_id)
            out_users = get_rollcall_out_users(rc_db_id)
            if not in_users and not out_users:
                await bot.answer_callback_query(call.id, "No IN users found for this session.")
                return
            saved = load_ghost_selections(cid, rc_db_id)
            _ghost_selections[(cid, rc_db_id)] = saved if saved else set()
            await bot.answer_callback_query(call.id)
            _picker_open(cid, mid, "review")
            await safe_edit_text(cid, mid, _GHOST_PROMPT,
                                 reply_markup=_review_markup(cid, rc_db_id, in_users, out_users))
            return

        # The grid's toggles below share one shape: read the lists ONCE,
        # change the mark, answer the tap at once (the toast is the
        # feedback), then redraw the keyboard coalesced — outside any lock.
        is_toggle = data.startswith(("ghost_moreout_", "ghost_lessout_", "ghost_togp_",
                                     "ghost_late_", "ghost_latep_", "ghost_tog_"))
        if is_toggle:
            parts = data.split("_", 3)
            if len(parts) < 3 or (len(parts) < 4 and not data.startswith(
                    ("ghost_moreout_", "ghost_lessout_"))):
                await bot.answer_callback_query(call.id)
                return
            rc_db_id = int(parts[2])
            key = (cid, rc_db_id)
            in_users = get_rollcall_in_users(rc_db_id)
            out_users = get_rollcall_out_users(rc_db_id)
            if key not in _ghost_selections:
                _ghost_selections[key] = load_ghost_selections(cid, rc_db_id) or set()
            selected = _ghost_selections[key]
            from services import late_arrivals as late_svc

            # ── ghost_moreout / ghost_lessout — show or hide the late drop-outs
            if data.startswith(("ghost_moreout_", "ghost_lessout_")):
                if data.startswith("ghost_moreout_"):
                    _ghost_show_out.add(key)
                else:
                    _ghost_show_out.discard(key)
                await bot.answer_callback_query(call.id)

            # ── ghost_togp / ghost_tog — 👻 no-show (proxy / member) ─────────
            elif data.startswith(("ghost_togp_", "ghost_tog_")):
                if data.startswith("ghost_togp_"):
                    # The button carries a short key, not the name (64-byte
                    # cap). Only a proxy on this session's card can be toggled.
                    ident = match_callback_name(parts[3], (
                        u["proxy_name"] for u in in_users + out_users
                        if u.get("proxy_name") is not None))
                    if ident is None:
                        await bot.answer_callback_query(
                            call.id, "That name isn't on this game's list any more.", show_alert=True)
                        return
                    late_kw = {"proxy_name": ident}
                    who = next((u for u in in_users + out_users if u.get("proxy_name") == ident), {})
                else:
                    ident = int(parts[3].split("_")[0])
                    late_kw = {"user_id": ident}
                    who = next((u for u in in_users + out_users
                                if u.get("proxy_name") is None and u.get("user_id") == ident), {})
                    if not who:
                        # Callback data is forgeable: only someone on this
                        # game's list can be marked (as for guests above).
                        await bot.answer_callback_query(
                            call.id, "That player isn't on this game's list.", show_alert=True)
                        return
                if await _refuse_recorded(call, rc_db_id, ident):
                    return
                name = _who_name(who) if who else str(ident)
                if ident in selected:
                    selected.discard(ident)
                    toast = f"✅ {name} showed up"
                else:
                    selected.add(ident)
                    # Late and a no-show exclude each other.
                    late_svc.set_late(cid, rc_db_id, late=False, marked_by=call.from_user.id,
                                      **late_kw)
                    toast = f"👻 {name} — no-show"
                save_ghost_selections(cid, rc_db_id, selected)
                await bot.answer_callback_query(call.id, toast)

            # ── ghost_late / ghost_latep — ⏰ late (services/late_arrivals) ──
            else:
                if parts[1] == "latep":
                    ident = match_callback_name(parts[3], (u["proxy_name"] for u in in_users
                                                             if u.get("proxy_name") is not None))
                    uid, pname = None, ident
                else:
                    uid = int(parts[3])
                    ident = uid if any(u.get("user_id") == uid for u in in_users) else None
                    pname = None
                if ident is None:
                    await bot.answer_callback_query(
                        call.id, "That player isn't on this game's IN list.", show_alert=True)
                    return
                if await _refuse_recorded(call, rc_db_id, ident):
                    return
                now_late = late_svc.who_key(uid, pname) not in late_svc.late_keys(rc_db_id)
                late_svc.set_late(cid, rc_db_id, user_id=uid, proxy_name=pname,
                                  late=now_late, marked_by=call.from_user.id)
                if now_late and ident in selected:
                    # Late and a no-show exclude each other.
                    selected.discard(ident)
                    save_ghost_selections(cid, rc_db_id, selected)
                who = next((u for u in in_users
                            if (u.get("proxy_name") if pname is not None else u.get("user_id")) == ident), {})
                name = _who_name(who) if who else str(ident)
                await bot.answer_callback_query(
                    call.id, f"⏰ {name} late" if now_late else f"✅ {name} on time")

            _picker_open(cid, mid, "review", force=False)
            await _redraw_picker(cid, rc_db_id, mid, "review",
                                 in_users=in_users, out_users=out_users)
            return

        # ── ghost_done ───────────────────────────────────────────────────────
        if data.startswith("ghost_done_"):
            rc_db_id = int(data.split("_", 2)[2])
            _picker_closed(cid, mid)    # no trailing redraw over the summary
            key = (cid, rc_db_id)
            if key not in _ghost_selections:
                saved = load_ghost_selections(cid, rc_db_id)
                if saved:
                    _ghost_selections[key] = saved
            selected = _ghost_selections.pop(key, set())
            _ghost_show_out.discard(key)
            mark_rollcall_absent_done(rc_db_id)

            logging.info(f"[{_ts()}] ghost_done: key={key}, selected from map={selected}")

            late_line = _late_summary(rc_db_id)
            already = ghost_svc.recorded(rc_db_id)
            if not selected and not already:
                # Selection canvas opened but no one tapped → everyone IN attended.
                _decrement_attended(cid, rc_db_id, get_rollcall_in_users(rc_db_id), set())
                await bot.answer_callback_query(call.id, "No no-shows — all marked as attended.")
                await _post_late_tags(cid, rc_db_id, set())
                await safe_edit_text(cid, call.message.message_id,
                                     "✅ No no-shows — all marked as attended." + late_line,
                                     reply_markup=_fix_markup(rc_db_id))
                return

            candidates = _ghost_candidates(rc_db_id)
            logging.info(f"[{_ts()}] Ghost callback: candidates={[u.get('first_name') or u.get('proxy_name') for u in candidates]}, selected={selected}")

            lines = apply_ghost_marking(cid, rc_db_id, selected, candidates)
            # Forgiveness is only ever owed to people who said IN — a late
            # drop-out was never on the attendance hook to begin with, so the
            # IN list stays the input here even though ghosts can come from
            # the OUT list too.
            _decrement_attended(cid, rc_db_id, get_rollcall_in_users(rc_db_id), selected)

            summary = "\n".join(lines)
            n_ghosts = len(set(selected) | already)
            if already - set(selected):
                summary += ("\n" if summary else "") + (
                    f"👻 {len(already - set(selected))} already recorded with the no-show penalty")
            await bot.answer_callback_query(call.id, f"{n_ghosts} ghost(s) recorded.")
            await _post_late_tags(cid, rc_db_id, selected)
            await safe_edit_text(cid, call.message.message_id,
                                 f"👻 Ghost session recorded!\n\n{summary}{late_line}",
                                 reply_markup=_fix_markup(rc_db_id))
            return

        # ── reconf_in / reconf_out ───────────────────────────────────────────
        # reconf_<in|out>_<index>_<uid>[_<rollcall db id>]. The vote goes to
        # the rollcall the prompt was about, found by db id inside the vote's
        # lock — never "whatever is at <index> now", which after an earlier
        # rollcall closed is a different one.
        if data.startswith("reconf_in_") or data.startswith("reconf_out_"):
            parts = data.split("_")
            choice = parts[1]
            rc_number = int(parts[2])
            uid = int(parts[3])
            data_rc_id = int(parts[4]) if len(parts) > 4 else None
            if call.from_user.id != uid:
                await bot.answer_callback_query(call.id, "This confirmation is not for you.")
                return
            rc_id = data_rc_id
            state = _pending_reconf.pop((cid, uid, rc_id), None) or {}
            res = None
            _username = call.from_user.username or None
            _display = _get_display_name(call.from_user)
            try:
                if choice == "in":
                    res = await voting_svc.vote_in(cid, uid, _display, _username,
                                                   comment=state.get('comment', ''),
                                                   rc_number=rc_number, rollcall_id=rc_id)
                else:
                    res = await voting_svc.vote_out(cid, uid, _display, _username,
                                                    rc_number=rc_number, rollcall_id=rc_id)
                rc_number = res["rc_number_1based"] - 1
            except alreadyInList:
                pass  # already in that status from a concurrent vote — still show confirmation
            except nameTaken as e:
                await bot.answer_callback_query(call.id, str(e), show_alert=True)
                await safe_edit_text(cid, call.message.message_id, str(e))
                return
            except (rollCallNotStarted, incorrectParameter):
                await bot.answer_callback_query(call.id, "Roll call no longer active.")
                await safe_edit_text(cid, call.message.message_id,
                                     "That rollcall has already closed — nothing was recorded.")
                return
            idx = find_rollcall_index(cid, rc_id, manager) if rc_id else rc_number
            rc = manager.get_rollcall(cid, idx) if idx is not None else None
            if choice == "in" and res is not None and res.get("action") == "waitlisted":
                await bot.answer_callback_query(call.id, "The list is full — you're on the waiting list.")
                head = f"⏳ {_display} is WAITING — the list is full."
            elif choice == "in":
                await bot.answer_callback_query(call.id, "💪 You're IN!")
                head = f"💪 {_display} committed to IN!"
            else:
                await bot.answer_callback_query(call.id, "❌ Marked as Out")
                head = f"❌ {_display} is out."
            from handlers.lifecycle import _build_panel_text
            body = f"\n\n{_build_panel_text(rc, idx + 1)}" if rc is not None else ""
            if not await safe_edit_text(cid, call.message.message_id, head + body):
                await safe_edit_text(cid, call.message.message_id, head)
            if res is not None and res.get("promoted"):
                # They had been put IN since the question: leaving gave the
                # spot to someone waiting, who has to hear about it.
                from handlers.promotion import announce_one
                await announce_one(cid, res["promoted"], res["rollcall"]["title"], rc_number + 1, rc)
            return

        # ── proxy_add ────────────────────────────────────────────────────────
        if data.startswith("proxy_add_"):
            parts = data.split("_", 3)
            rc_number = int(parts[2])

            # Only the admin who ran /sif can confirm it: the pending entry is
            # keyed on them. This used to fall back to an empty entry, so in
            # an admin-locked group ANY member could tap "Yes, add anyway" and
            # become the proxy's owner.
            proxy_owner_id = call.from_user.id
            proxy_name = _pending_proxy_name(cid, proxy_owner_id, parts[3])
            pending = _pending_proxy_add.pop((cid, proxy_owner_id, proxy_name), None)
            if pending is None:
                await bot.answer_callback_query(
                    call.id, "Only the admin who asked can confirm this (or it expired — run /sif again).",
                    show_alert=True)
                return
            if not await is_chat_admin(cid, proxy_owner_id):
                await bot.answer_callback_query(call.id, "⛔ Only admins can add proxies", show_alert=True)
                return

            from services import proxy as proxy_svc
            from exceptions import duplicateProxy, repeatlyName
            try:
                res = await proxy_svc.set_in_for(
                    cid, proxy_owner_id, call.from_user.first_name, proxy_name,
                    pending.get('comment', ''), rc_number,
                    rollcall_id=pending.get('rc_db_id'),
                    allow_member=True,      # confirming the admin's own /sif
                )
            except nameTaken as e:
                await bot.answer_callback_query(call.id, str(e), show_alert=True)
                await safe_edit_text(cid, call.message.message_id, f"⚠️ {e}")
                return
            except (rollCallNotStarted, incorrectParameter):
                await bot.answer_callback_query(call.id, "Rollcall not found")
                await safe_edit_text(cid, call.message.message_id,
                                     "That rollcall has already closed — nobody was added.")
                return
            except (duplicateProxy, repeatlyName) as e:
                await bot.answer_callback_query(call.id, str(e), show_alert=True)
                await safe_edit_text(cid, call.message.message_id, f"⚠️ {proxy_name} was not added: {e}")
                return

            rc_number_1 = res["rc_number_1based"]
            proxy_name = res.get("display_name") or proxy_name   # as recorded
            if res["action"] == "waitlisted":
                await bot.answer_callback_query(call.id, f"⏳ {proxy_name} is WAITING")
                await safe_edit_text(cid, call.message.message_id,
                                     f"⏳ IN is full — {proxy_name} added to the WAITING list")
            else:
                await bot.answer_callback_query(call.id, f"✅ Added {proxy_name}")
                await safe_edit_text(cid, call.message.message_id, f"✅ {proxy_name} added to IN list")
            # force_new=False (the default everywhere else a vote lands: /in,
            # /sif with no ghost history, every panel button) — quietly edits
            # the existing panel in place instead of posting a second, brand
            # new wall of text under the confirmation.
            #
            # This used to be force_new=True, which was the one path in the
            # whole app that behaved this way. The practical effect: whether
            # /sif's target had ghosted before became the hidden variable that
            # decided whether the group saw a fresh full list or a quiet edit
            # to an existing message elsewhere in the chat — reported as
            # "sometimes it shows the whole list, sometimes it doesn't".
            await _redraw(cid, (res.get("rollcall") or {}).get("id"))
            return

        # ── proxy_cancel ─────────────────────────────────────────────────────
        if data.startswith("proxy_cancel_"):
            parts = data.split("_", 3)
            proxy_name = _pending_proxy_name(cid, call.from_user.id, parts[3] if len(parts) > 3 else "")
            if _pending_proxy_add.pop((cid, call.from_user.id, proxy_name), None) is None:
                await bot.answer_callback_query(call.id, "This confirmation is not for you.", show_alert=True)
                return
            await bot.answer_callback_query(call.id, "❌ Cancelled")
            await safe_edit_text(cid, call.message.message_id, "❌ Cancelled — user not added")
            return

        # ── delconf_yes / delconf_no ─────────────────────────────────────────
        if data.startswith("delconf_yes_") or data.startswith("delconf_no_"):
            parts = data.split("_", 3)
            if len(parts) < 4:
                await bot.answer_callback_query(call.id)
                return
            confirmed = parts[1] == "yes"
            cb_rc_number = int(parts[2])
            admin_id = int(parts[3])

            if call.from_user.id != admin_id:
                await bot.answer_callback_query(call.id, "This action is not for you.", show_alert=True)
                return

            pending = _pending_deletes.pop((cid, admin_id), None)
            if pending and pending.get('rc_number') != cb_rc_number:
                _pending_deletes[(cid, admin_id)] = pending
                await bot.answer_callback_query(call.id, "Rollcall mismatch — please retry.", show_alert=True)
                return
            if not confirmed or pending is None:
                await bot.answer_callback_query(call.id, "❌ Cancelled")
                await safe_edit_text(cid, call.message.message_id, "❌ Delete cancelled.")
                return

            name = pending['name']
            rc_number = pending['rc_number']
            try:
                async with manager.get_chat_write_lock(cid):
                    # By the db id stashed when /delete_user was typed — the
                    # prompt may have sat while an earlier rollcall closed.
                    del_result = admin_svc.delete_user_from_rollcall(
                        cid, rc_number, name, admin_id, call.from_user.first_name,
                        rollcall_id=pending.get('rc_db_id'),
                    )
                    rc_number = del_result["rc_number_1based"] - 1
                    rc_after = manager.get_rollcall(cid, rc_number)
            except rollCallNotStarted:
                await bot.answer_callback_query(call.id, "Rollcall already closed")
                await safe_edit_text(cid, call.message.message_id,
                                     "⚠️ That rollcall has already closed — nobody was removed.")
                return
            except incorrectParameter:
                await bot.answer_callback_query(call.id, "User not found")
                await safe_edit_text(cid, call.message.message_id, f"⚠️ User *{_esc_md(name)}* not found.", parse_mode="Markdown")
                return
            # Saved: answer the tap first, then the group. Each send is
            # best_effort — a refused one must not read as a failed removal.
            await best_effort(bot.answer_callback_query(call.id, f"✅ Deleted {name}"), "tap answer", cid)
            await safe_edit_text(cid, call.message.message_id, f"✅ *{_esc_md(name)}* removed from rollcall #{rc_number + 1}.", parse_mode="Markdown")
            # Removing someone from a capped IN list frees a slot, so the
            # waitlist drains just as it does on /out — announce it.
            if del_result.get("promoted") and rc_after is not None:
                from handlers.promotion import announce_promotions
                await best_effort(announce_promotions(
                    cid, del_result["promoted"], rc_after.title, rc_number + 1, rc_after
                ), "promotion notice", cid)
            await _redraw(cid, get_rc_db_id(rc_after))
            return

        # ── ovrd_yes / ovrd_no ───────────────────────────────────────────────
        if data.startswith("ovrd_yes_") or data.startswith("ovrd_no_"):
            parts = data.split("_", 3)
            confirmed = parts[1] == "yes"
            admin_id = int(parts[3])

            if call.from_user.id != admin_id:
                await bot.answer_callback_query(call.id, "This action is not for you.", show_alert=True)
                return

            pending = _pending_overrides.pop((cid, admin_id), None)
            # Two questions open: the older one's button must not make the newer move.
            if pending and str(pending["rc_number"]) != parts[2]:
                _pending_overrides[(cid, admin_id)] = pending
                await bot.answer_callback_query(call.id, "Rollcall mismatch — please retry.", show_alert=True)
                return
            if not confirmed or pending is None:
                await bot.answer_callback_query(call.id, "❌ Cancelled")
                await safe_edit_text(cid, call.message.message_id, "❌ Override cancelled.")
                return

            user = pending['user']
            status = pending['new_status']
            rc_number = pending['rc_number']

            # Exactly the member and the rollcall the admin confirmed: by db
            # id and user id, inside the lock. There used to be a fallback
            # here that, when the member wasn't found, re-added them with
            # rc.addIn/addOut directly — onto whichever rollcall sat at the
            # old position, or back onto a list they had just been deleted
            # from. Not found now means not found.
            try:
                async with manager.get_chat_write_lock(cid):
                    ovrd_result = admin_svc.set_user_status(
                        cid, rc_number, user.name, status, admin_id, call.from_user.first_name,
                        rollcall_id=pending.get('rc_db_id'), user_id=user.user_id,
                    )
                    rc_number = ovrd_result["rc_number_1based"] - 1
                    rc = manager.get_rollcall(cid, rc_number)
            except rollCallNotStarted:
                await bot.answer_callback_query(call.id, "Rollcall already closed")
                await safe_edit_text(cid, call.message.message_id,
                                     "⚠️ That rollcall has already closed — nothing was changed.")
                return
            except incorrectParameter as e:
                await bot.answer_callback_query(call.id, "Not changed")
                await safe_edit_text(cid, call.message.message_id, f"⚠️ {e}")
                return
            ovrd_promoted = ovrd_result.get("promoted") or []

            await best_effort(bot.answer_callback_query(call.id, f"✅ Moved to {status.upper()}"), "tap answer", cid)
            await safe_edit_text(cid, call.message.message_id, f"✅ *{_esc_md(user.name)}* → *{status.upper()}* in rollcall #{rc_number + 1}.", parse_mode="Markdown")
            if not manager.get_shh_mode(cid):
                await best_effort(bot.send_message(
                    cid, f"✅ Done! {user.name}'s status for '{rc.title}' updated to {status.upper()}."),
                    "status notice", cid)
            if ovrd_promoted and rc is not None:
                from handlers.promotion import announce_promotions
                await best_effort(announce_promotions(cid, ovrd_promoted, rc.title, rc_number + 1, rc),
                                  "promotion notice", cid)
            await _redraw(cid, get_rc_db_id(rc))
            return

        # ── mabs_sel ─────────────────────────────────────────────────────────
        if data.startswith("mabs_sel_"):
            rc_db_id = int(data.split("_", 2)[2])
            in_users = get_rollcall_in_users(rc_db_id)
            out_users = get_rollcall_out_users(rc_db_id)
            if not in_users and not out_users:
                await bot.answer_callback_query(call.id, "No IN users found for this session.")
                await safe_edit_text(cid, call.message.message_id, "⚠️ No IN users were found for this session.")
                return
            _ghost_selections[(cid, rc_db_id)] = set()
            _ghost_show_out.discard((cid, rc_db_id))
            _picker_open(cid, mid, "review")
            markup = _build_ghost_select_keyboard(rc_db_id, in_users, set(), out_users=out_users)
            await bot.answer_callback_query(call.id)
            await safe_edit_text(cid, call.message.message_id, _GHOST_PROMPT, reply_markup=markup)
            return

        await bot.answer_callback_query(call.id, "Unknown ghost action")

    except Exception as e:
        err_str = str(e)
        if "query is too old" in err_str or "query ID is invalid" in err_str:
            logging.warning(f"[{_ts()}] Stale ghost callback ignored ({call.data[:50]}): {err_str[:80]}")
            return
        logging.exception("Error in ghost_callback_handler")
        try:
            await bot.answer_callback_query(call.id, "⚠️ Something went wrong.")
        except Exception:
            pass  # already logged above; nothing more useful to do if even the alert fails
