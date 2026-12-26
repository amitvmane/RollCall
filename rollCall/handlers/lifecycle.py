"""
Lifecycle handlers: /src, /erc, /set_title, /panel, inline keyboards, panel machinery,
notify_proxy_owner_wait_to_in, and the btn_* callback handler.
"""
from utils.tasks import spawn as _spawn
import asyncio
import logging
import os
import re
from datetime import datetime

import pytz
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

from bot_state import (
    bot, best_effort, _panel_msg_ids, _pending_deletes, _pending_overrides, markup_sig,
    _pending_cancel_reason, _prune_pending, _pending_live,
    _log_task_exc,
    _is_rate_limited, _get_display_name, format_mention_with_name,
    format_mention_with_name_md, voter_name_md, _esc_md,
    warn_no_username, _dm_promoted_real_user, get_rc_db_id, reply_error,
    safe_edit_text, safe_edit_markup, is_chat_admin, send_long,
)
from config import ADMINS
from exceptions import (
    rollCallNotStarted, insufficientPermissions, parameterMissing, incorrectParameter,
    duplicateProxy, repeatlyName, amountOfRollCallsReached, alreadyInList,
    rollCallClosed,
)
from functions import admin_rights, roll_call_not_started
from models import User
from rollcall_manager import manager
from services.common import ensure_rc_number, find_rollcall_index, rc_db_id as _rc_db_id
import chat_outbox
import db
from db import update_rollcall
from services import rollcalls as rollcalls_svc
from services import voting as voting_svc


def _ts() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _build_panel_text(rc, rc_number: int) -> str:
    """Build the panel text. The web link is exposed via the inline keyboard
    button (_group_web_url), so we don't duplicate it in the message body."""
    from utils.text import TG_TEXT_LIMIT, _u16
    text = ""
    # One message, always: past Telegram's limit it refuses the post AND
    # every later edit, so the group's panel would just stop. Long notes give
    # way first; names only if hundreds of them don't fit on their own.
    for notes in (None, 20, 0):
        text = (rc.allList(notes) if notes is not None else rc.allList()).replace("__RCID__", str(rc_number))
        if _u16(text) <= TG_TEXT_LIMIT:
            return text
    tail = "\n… more on the web page and /lists"
    lines = text.split("\n")
    while lines and _u16("\n".join(lines) + tail) > TG_TEXT_LIMIT:
        lines.pop()
    return "\n".join(lines) + tail


def record_panel(cid: int, rc_number: int, rc, msg_id: int, persist: bool = True, drawn=None) -> None:
    """Message `msg_id` is this rollcall's panel now. Filed under the number
    the rollcall has NOW: posting can wait out a rate limit, and if another
    one closed meanwhile `rc_number` names a different rollcall — its next
    vote then redrew the wrong message. drawn: the (text, markup) it shows,
    so live_sync redraws it if something changed while it was going out."""
    rc_id = _rc_db_id(rc)
    if rc_id:
        idx = find_rollcall_index(cid, rc_id, manager)
        if idx is None:
            return   # closed while the panel was going out
        rc_number = idx + 1
        if drawn:
            _panel_drawn[(cid, rc_id)] = (drawn[0], markup_sig(drawn[1]))
    _panel_msg_ids[(cid, rc_number)] = msg_id
    if persist:
        _persist_panel_msg_id(rc, msg_id)


def setup_note_text(rc, rc_number: int, dues_enabled: bool = False):
    """The one-time 'not set yet' note for a rollcall that just opened, or
    None when its time, location and fee are all set. The panel hides an
    unset line, so this is where an admin hears it's missing — once, at
    open, never on a redraw."""
    from services.common import game_time
    suffix = f" ::{rc_number}" if rc_number > 1 else ""
    missing = []
    if game_time(rc) is None:
        missing.append(("time", f"/srt DD-MM-YYYY HH:MM{suffix}"))
    if not str(getattr(rc, "location", None) or "").strip():
        missing.append(("location", f"/loc <place>{suffix}"))
    if getattr(rc, "event_fee", None) in (None, ""):
        missing.append(("fee (needed for /settle_dues)" if dues_enabled else "fee",
                        f"/ef <amount>{suffix}"))
    if not missing:
        return None
    from services.common import rollcall_name
    return (f"📝 Not set yet for {rollcall_name(rc, rc_number)}: "
            + ", ".join(m for m, _ in missing) + ".\nAdmins can set them with:\n"
            + "\n".join(c for _, c in missing))


async def post_setup_note(cid: int, rc_number: int) -> None:
    """Post setup_note_text after a NEW rollcall's panel — every way one
    opens (/src, /repeat, templates, schedules, web, REST) calls this once.
    Best-effort and quiet in shh mode; never call it under the chat lock."""
    try:
        from identity_space import is_local_chat
        if is_local_chat(cid) or manager.get_shh_mode(cid):
            return
        rc = manager.get_rollcall(cid, rc_number - 1)
        if rc is None:
            return
        dues = bool((db.get_or_create_chat(cid) or {}).get("dues_enabled"))
        text = setup_note_text(rc, rc_number, dues)
    except Exception:
        # A note is never worth failing the open it follows (the scheduler
        # still has to stamp and start the reminder loop after this).
        logging.exception("[setup note] chat=%s rc=%s", cid, rc_number)
        return
    if text:
        await best_effort(bot.send_message(cid, text), "setup note", cid)


_NOT_DONE = object()


def _close_panel_bookkeeping(cid: int, ended_number: int, result: dict, rc_id):
    """The STATE half of closing a rollcall — call it under the chat write
    lock, right after the service closed it.

    Forgets the closed rollcall's panel and moves every later rollcall's
    panel id down to its new number, so whatever runs once the lock is
    released (a vote on the renumbered rollcall) edits the right message.
    Returns the closed panel's message id (or None) for _strip_panel.

    Announcing is deliberately NOT done here: a Telegram send under the lock
    can wait out a rate limit, and every vote in the chat would wait with it.
    """
    msg_id = _panel_msg_ids.pop((cid, ended_number), None)
    from handlers.teams import forget_rollcall
    forget_rollcall(cid, rc_id)
    if msg_id is None and rc_id:
        try:
            msg_id = (db.get_rollcall(rc_id) or {}).get("panel_msg_id")
        except Exception:
            msg_id = None
    for entry in sorted(result["renumbered"], key=lambda x: x["old"]):
        old_key = (cid, entry["old"])
        if old_key in _panel_msg_ids:
            _panel_msg_ids[(cid, entry["new"])] = _panel_msg_ids.pop(old_key)
    return msg_id


async def _strip_panel(cid: int, msg_id) -> None:
    """Take the closed panel's buttons away.

    A panel left with live buttons after /erc or /xrc kept addressing
    "rollcall #N" — and once the next rollcall slid into #N, tapping IN on the
    dead panel voted in the wrong one. Best-effort: the rollcall is closed
    either way, and a message someone deleted must not turn into an error.
    """
    if msg_id:
        await safe_edit_markup(cid, msg_id, reply_markup=None)


async def _redraw_renumbered_panels(cid: int, result: dict) -> None:
    """Redraw the existing panel of every rollcall that moved up a number.

    Their panels still said the old "ID: N" (and its buttons' labels) until
    someone voted on them, so a member typing `/in ::N` from the panel hit
    the wrong rollcall or none. Edits go through _update_panel, so they are
    coalesced and paced like any other redraw. Runs in shh mode too — it
    corrects existing messages, it doesn't announce anything.
    """
    moved = {e["new"] for e in result.get("renumbered") or []}
    for idx, rollcall in enumerate(manager.get_rollcalls(cid)):
        if idx + 1 in moved:
            await best_effort(_update_panel(cid, idx + 1, rollcall), "renumbered panel", cid)


async def announce_milestones(cid: int, result: dict) -> None:
    """One grouped post of the milestones an ended game produced
    (services.badges.render) — for every way a game ends: /erc, the panel,
    the scheduler, the web page and the API. Celebratory, so shh mode skips
    it. Call outside the chat lock. A games milestone is remembered when it
    is collected, so a path that skipped this post lost it for good."""
    hits = result.get("badges") or []
    if not hits or manager.get_shh_mode(cid):
        return
    try:
        from services.badges import render
        text = render(hits, (result.get("ended") or {}).get("title") or "")
        if text:
            await bot.send_message(cid, text)
    except Exception:
        logging.exception("Failed to send milestone announcement")


async def _post_end_cleanup(cid: int, ended_number: int, result: dict, rc_title: str = "",
                            settle_nudge: bool = True, retired=_NOT_DONE) -> None:
    """Panel-ID cleanup, ghost prompt, and renumber announcements after a rollcall ends.

    Called by /erc and /settle_dues (whenever /settle_dues ends an active rollcall).
    `ended_number` is 1-based. `result` is the dict from rollcalls_svc.end_rollcall.
    `settle_nudge=False` skips the pinned settle reminder — used by the
    /settle_dues paths, where settlement is already in progress or done.

    `retired` — callers that closed the rollcall under the chat write lock
    pass what _close_panel_bookkeeping returned there, and call this AFTER
    releasing the lock. Left out, the bookkeeping happens here (callers that
    don't hold the lock).
    """
    if retired is _NOT_DONE:
        retired = _close_panel_bookkeeping(cid, ended_number, result, result.get("rc_db_id"))
    await _strip_panel(cid, retired)

    await announce_milestones(cid, result)

    rc_db_id = result.get("rc_db_id")
    ghost_eligible = bool(result.get("ghost_eligible"))

    chat_row = db.get_or_create_chat(cid)
    dues_enabled = bool(chat_row.get("dues_enabled"))

    if dues_enabled and rc_db_id:
        # Ghost/penalty marking now happens as part of /settle_dues (right
        # before the financial close), not immediately here — attendance
        # ending and money-settling used to drift apart across two separate
        # moments/admins. Persistent nudge (pinned + Settle-now button); the
        # penalty panel itself opens from the settle flow.
        if settle_nudge:
            from handlers.dues import send_settle_nudge
            try:
                await send_settle_nudge(cid, rc_db_id, rc_title)
            except Exception:
                logging.exception("Failed to send settle nudge")
    elif ghost_eligible:
        ghost_markup = InlineKeyboardMarkup(row_width=2)
        ghost_markup.add(
            InlineKeyboardButton(
                "📝 Mark late / no-shows",
                callback_data=f"ghost_yes_{result['ghost_rc_db_id']}"
            ),
            InlineKeyboardButton(
                "✅ All on time",
                callback_data=f"ghost_no_{result['ghost_rc_db_id']}"
            ),
        )
        title_hint = f" for '{rc_title}'" if rc_title else ""
        try:
            sent = await bot.send_message(cid, f"📋 Anyone late or a no-show{title_hint}?",
                                          reply_markup=ghost_markup)
            from handlers.ghost import track_review
            track_review(cid, result["ghost_rc_db_id"], getattr(sent, "message_id", None))
        except Exception:
            logging.exception("ghost prompt not sent (chat=%s)", cid)

    updated_rollcalls = manager.get_rollcalls(cid)
    # Only when a number actually changed: ending the last rollcall used to
    # post "IDs updated:" with nothing under it and re-post every other one.
    if updated_rollcalls and result.get("renumbered"):
        lines = [f"⚠️ Rollcall #{ended_number} ended. IDs updated:"]
        for entry in result["renumbered"]:
            lines.append(f"  #{entry['old']} '{entry['title']}' → #{entry['new']}")
        if not manager.get_shh_mode(cid):
            await best_effort(bot.send_message(cid, "\n".join(lines)), "renumber notice", cid)
            for idx, rollcall in enumerate(updated_rollcalls):
                new_id = idx + 1
                text = f"Rollcall number {new_id}\n\n" + _build_panel_text(rollcall, new_id)
                await best_effort(bot.send_message(cid, text), "renumbered list", cid)
        await _redraw_renumbered_panels(cid, result)


async def _post_cancel_cleanup(cid: int, ended_number: int, result: dict, retired=_NOT_DONE) -> None:
    """Panel-ID cleanup and renumber announcements after a rollcall is cancelled.

    Mirrors _post_end_cleanup's renumber-announcement shape exactly (same
    plain-text repost, no badges/ghost/settle-nudge step — a cancelled
    session recorded no stats, so there is nothing to settle or ghost-check).
    Shared by /xrc and the panel's Cancel button so the two paths can't drift.
    `retired` as in _post_end_cleanup.
    """
    if retired is _NOT_DONE:
        retired = _close_panel_bookkeeping(cid, ended_number, result,
                                           (result.get("cancelled") or {}).get("id"))
    await _strip_panel(cid, retired)

    updated_rollcalls = manager.get_rollcalls(cid)
    # Only when a number actually changed: ending the last rollcall used to
    # post "IDs updated:" with nothing under it and re-post every other one.
    if updated_rollcalls and result.get("renumbered"):
        lines = [f"⚠️ Rollcall #{ended_number} cancelled. IDs updated:"]
        for entry in result["renumbered"]:
            lines.append(f"  #{entry['old']} '{entry['title']}' → #{entry['new']}")
        if not manager.get_shh_mode(cid):
            await best_effort(bot.send_message(cid, "\n".join(lines)), "renumber notice", cid)
            for idx, rollcall in enumerate(updated_rollcalls):
                new_id = idx + 1
                text = f"Rollcall number {new_id}\n\n" + _build_panel_text(rollcall, new_id)
                await best_effort(bot.send_message(cid, text), "renumbered list", cid)
        await _redraw_renumbered_panels(cid, result)


def _group_web_url(cid: int, rc_id=None, go: str = "") -> str:
    """The permanent group web URL for a keyboard button, or empty string.
    rc_id opens the page on that game; go="teams" also scrolls to its teams
    (app.js, _arrival)."""
    base = os.environ.get("WEB_BASE_URL", "").rstrip("/")
    if not base:
        return ""
    try:
        from db import get_or_create_chat
        chat = get_or_create_chat(cid)
        token = chat.get("group_web_token")
        if not token:
            return ""
        query = "&".join([f"rc={rc_id}"] * bool(rc_id) + [f"go={go}"] * bool(go))
        return f"{base}/web/group/{token}" + (f"?{query}" if query else "")
    except Exception:
        return ""


# ── Inline keyboards ──────────────────────────────────────────────────────────

def _btn(action: str, rc_number: int, rc_id) -> str:
    """Callback data for a panel button: btn_<action>_<N>_<rollcall db id>.

    N is only the label the panel was drawn with; the db id is what the tap
    acts on. Positions shift when an earlier rollcall closes, and a button
    that resolved "#2" by position after #1 ended would act on whatever is
    #2 now. The legacy three-part form (no id) is still accepted for panels
    posted before this change — see callback_handler.
    """
    if rc_id:
        return f"btn_{action}_{rc_number}_{rc_id}"
    return f"btn_{action}_{rc_number}"


async def get_status_keyboard(rc_number: int, chat_id: int) -> InlineKeyboardMarkup:
    """The vote panel's keyboard. Always offers the web link when one exists.

    chat_id is required and the URL is derived HERE rather than passed in.
    It used to be an optional `web_url` that each of eleven call sites had to
    remember to compute, and two of them — both in the scheduler — did not.
    The effect was invisible in testing and obvious in use: a rollcall the
    scheduler started came up with no "Vote on Web" button, and then grew one
    the moment somebody voted, because the vote path rebuilt the panel
    through a call site that did pass it.

    An optional argument that silently degrades a feature is the bug. Taking
    the chat id instead means there is nothing left to omit. The rollcall's
    db id (stamped into every button) is derived here for the same reason.
    """
    rc = manager.get_rollcall(chat_id, rc_number - 1)
    rc_id = _rc_db_id(rc) if rc is not None else None
    web_url = _group_web_url(chat_id, rc_id)
    markup = InlineKeyboardMarkup(row_width=3)
    markup.add(
        InlineKeyboardButton("✅ IN",       callback_data=_btn("in", rc_number, rc_id)),
        InlineKeyboardButton("❌ OUT",      callback_data=_btn("out", rc_number, rc_id)),
        InlineKeyboardButton("❓ MAYBE",    callback_data=_btn("maybe", rc_number, rc_id)),
    )
    row = [InlineKeyboardButton("📋 Lists", callback_data=_btn("lists", rc_number, rc_id))]
    # Teams are opt-in per group (services/teams.py) — no button while off.
    from services import teams as teams_svc
    if teams_svc.enabled(chat_id):
        row.append(InlineKeyboardButton("⚽ Teams", callback_data=_btn("teams", rc_number, rc_id)))
    row.append(InlineKeyboardButton("🔄 Refresh", callback_data=_btn("refresh", rc_number, rc_id)))
    markup.add(*row)
    if web_url:
        markup.add(InlineKeyboardButton("🌐 Vote on Web", url=web_url))
    markup.add(
        InlineKeyboardButton(f"🛑 End RollCall #{rc_number}", callback_data=_btn("end", rc_number, rc_id))
    )
    markup.add(
        InlineKeyboardButton(f"🗑 Cancel RollCall #{rc_number}", callback_data=_btn("cancelrc", rc_number, rc_id))
    )
    return markup


async def get_lists_keyboard(rc_number: int, rc_id) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("✅ Who's IN",    callback_data=_btn("wi", rc_number, rc_id)),
        InlineKeyboardButton("❌ Who's OUT",   callback_data=_btn("wo", rc_number, rc_id)),
    )
    markup.add(
        InlineKeyboardButton("❓ Who's Maybe", callback_data=_btn("wm", rc_number, rc_id)),
        InlineKeyboardButton("⏳ Waiting",     callback_data=_btn("ww", rc_number, rc_id)),
    )
    markup.add(InlineKeyboardButton("🔙 Back", callback_data=_btn("status", rc_number, rc_id)))
    return markup


async def get_end_confirm_keyboard(rc_number: int, rc_id) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("✅ Yes",    callback_data=_btn("endconfirm", rc_number, rc_id)),
        InlineKeyboardButton("❌ Cancel", callback_data=_btn("endcancel", rc_number, rc_id)),
    )
    return markup


async def get_end_question_keyboard(rc_number: int, rc_id, keep_action: str = "endkeep") -> InlineKeyboardMarkup:
    """Did the game happen? — Played ends it (btn_endconfirm), Cancelled goes
    to the cancel-reason step (btn_cancelyes), Keep leaves it open. The panel
    passes keep_action="endcancel" so "keep" redraws the panel; the /erc
    question uses "endkeep", which just closes the question."""
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("✅ Played — end it", callback_data=_btn("endconfirm", rc_number, rc_id)),
        InlineKeyboardButton("🚫 Cancelled", callback_data=_btn("cancelyes", rc_number, rc_id)),
    )
    markup.add(InlineKeyboardButton("↩️ Keep it open", callback_data=_btn(keep_action, rc_number, rc_id)))
    return markup


# One-tap cancel reasons under "Reason for cancelling?" (btn_cancelwhy<code>).
CANCEL_REASONS = {
    "rain": "🌧 Rain / weather",
    "venue": "🏟 Venue unavailable",
    "few": "👥 Not enough players",
}


async def get_cancelrc_confirm_keyboard(rc_number: int, rc_id) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("✅ Yes, cancel", callback_data=_btn("cancelyes", rc_number, rc_id)),
        InlineKeyboardButton("❌ No",          callback_data=_btn("canceldismiss", rc_number, rc_id)),
    )
    return markup


async def get_cancelrc_skip_keyboard(rc_number: int, rc_id) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=1)
    for code, label in CANCEL_REASONS.items():
        markup.add(InlineKeyboardButton(label, callback_data=_btn("cancelwhy" + code, rc_number, rc_id)))
    markup.add(InlineKeyboardButton("⏭ Skip", callback_data=_btn("cancelskip", rc_number, rc_id)))
    return markup


# ── Panel machinery ───────────────────────────────────────────────────────────

def _persist_panel_msg_id(rc, msg_id: int) -> None:
    rc_db_id = getattr(rc, 'db_id', None) or getattr(rc, 'id', None)
    if rc_db_id:
        rc.panel_msg_id = msg_id
        update_rollcall(rc_db_id, panel_msg_id=msg_id)


async def _update_panel(cid: int, rc_number: int, rc, force_new: bool = False) -> None:
    """Update the status panel for a rollcall.

    Edits the existing panel in place (a new message only if there is none,
    or it was deleted). force_new — always sends a fresh message (/panel).

    Bursts: when refreshes for the same rollcall overlap — ten votes in one
    second — the first is drawn now and the rest are folded into ONE more
    redraw once the burst settles, which reads the state as it is then
    (chat_outbox.coalesce). A refresh that doesn't overlap another is drawn
    immediately, exactly as before.

    Every draw re-finds the rollcall by db id and uses its number AT THAT
    MOMENT. `rc_number` is only where the caller last saw it: a vote's
    confirmation can wait out a rate limit for seconds, and if another
    rollcall closes meanwhile this one is renumbered — drawing with the
    caller's number labelled it "ID: 2" when it was now #1, and typed
    `/in ::2` failed. A rollcall that closed meanwhile isn't redrawn at all
    (that would put live buttons back on a closed panel).
    """
    from identity_space import is_local_chat
    if is_local_chat(cid):
        return   # web-only group: no Telegram chat, so no panel — the web page is the list
    rc_id = _rc_db_id(rc)
    if force_new or not rc_id:
        await _render_panel(cid, rc_number, rc, force_new=force_new)
        await _refresh_team_sheets(cid, rc_id)
        return

    async def _draw_current():
        idx = find_rollcall_index(cid, rc_id, manager)
        if idx is None:
            return
        await _render_panel(cid, idx + 1, manager.get_rollcall(cid, idx))

    await chat_outbox.coalesce(("panel", cid, rc_id), _draw_current, _draw_current)
    await _refresh_team_sheets(cid, rc_id)


async def _refresh_team_sheets(cid: int, rc_id) -> None:
    """Whatever changed the panel (a vote from any surface) may have changed
    the teams: bring the game's team sheets on Telegram up to date too. Edits
    only, and only messages whose content changed (handlers.teams). In the
    background: a vote's reply (Telegram or web) must not wait on paced
    sheet edits."""
    from handlers.teams import _live, refresh_sheets
    if rc_id and _live.get((cid, rc_id)):
        from utils.tasks import spawn
        spawn(refresh_sheets(cid, rc_id))


# What each panel last showed, (chat, rollcall id) → (text, keyboard). The
# live_sync loop redraws a panel whose rollcall no longer matches it — a
# change that reached the rollcall without a redraw, from any surface.
_panel_drawn: dict = {}


async def _render_panel(cid: int, rc_number: int, rc, force_new: bool = False) -> None:
    """Draw the panel from `rc` as it is now (sends are paced below — see
    chat_outbox.install_request_pacing)."""
    key = (cid, rc_number)

    if key not in _panel_msg_ids and getattr(rc, 'panel_msg_id', None):
        _panel_msg_ids[key] = rc.panel_msg_id

    text = _build_panel_text(rc, rc_number)
    markup = await get_status_keyboard(rc_number, cid)
    drawn_key = (cid, _rc_db_id(rc))

    if not force_new:
        existing_msg_id = _panel_msg_ids.get(key)
        if existing_msg_id:
            from handlers.teams import forget_message
            forget_message(cid, existing_msg_id)   # the panel takes back a ⚽ Teams view
            try:
                await bot.edit_message_text(text, cid, existing_msg_id, reply_markup=markup)
                _panel_drawn[drawn_key] = (text, markup_sig(markup))
                return
            except Exception as e:
                err = str(e).lower()
                if "message is not modified" in err:
                    _panel_drawn[drawn_key] = (text, markup_sig(markup))
                    return
                if chat_outbox.is_rate_limited(e):
                    # Telegram is throttling this chat. Posting a whole new
                    # panel instead (the fallback below) would only add to
                    # the flood and leave a duplicate list behind.
                    raise
                logging.debug(f"Panel edit failed for ({cid}, {rc_number}): {e}")

    sent = await bot.send_message(cid, text, reply_markup=markup)
    record_panel(cid, rc_number, rc, sent.message_id)
    _panel_drawn[drawn_key] = (text, markup_sig(markup))


async def show_panel_for_rollcall(chat_id: int, rc_number: int, force_new: bool = False):
    rollcalls = manager.get_rollcalls(chat_id)
    index = rc_number - 1
    if index < 0 or index >= len(rollcalls):
        return
    rc = rollcalls[index]
    await _update_panel(chat_id, rc_number, rc, force_new=force_new)


# ── Proxy owner notification ──────────────────────────────────────────────────

async def notify_proxy_owner_wait_to_in(rc, moved_user: User, cid, title: str, rc_number: int):
    try:
        proxy_owners = getattr(rc, "proxy_owners", None)
        if not proxy_owners:
            return
        user_key = moved_user.user_id
        owner_id = proxy_owners.get(user_key)
        if not owner_id:
            return
        try:
            member = await bot.get_chat_member(cid, owner_id)
            if member.user.username:
                owner_mention = f"@{_esc_md(member.user.username)}"
            else:
                owner_mention = f"[{_esc_md(member.user.first_name)}](tg://user?id={owner_id})"
        except Exception:
            owner_mention = "Proxy owner"

        txt = f"{owner_mention}, your proxy {format_mention_with_name_md(moved_user)} → IN for '{_esc_md(title)}' (ID: {rc_number})"
        await bot.send_message(cid, txt, parse_mode="Markdown")

        try:
            await bot.send_message(
                owner_id,
                f"🎉 Your proxy *{_esc_md(moved_user.name)}* got promoted from WAITING → IN for *{_esc_md(title)}* (ID: {rc_number})!",
                parse_mode="Markdown",
            )
        except Exception:
            pass  # DM best-effort (user may have blocked the bot / never started a chat with it) — the group announcement above already happened
    except Exception:
        logging.exception("Failed to notify proxy owner for WAITING→IN")


# ── repeat= flag (shared by /start_roll_call and /repeat) ──────────────────────
# Auto-creates/refreshes a template from a fresh rollcall's own settings and
# schedules it to recur — a one-step shortcut for the common "same game every
# week" case that would otherwise need /set_template + /schedule_template.

_REPEAT_FLAG_RE = re.compile(r"^repeat=(\w+)$", re.IGNORECASE)
_REPEAT_TYPES = {"daily", "weekly", "biweekly", "monthly"}


def _extract_repeat_flag(tokens: list) -> tuple:
    """Scan title tokens for a `repeat=<type>` flag (anywhere, not just
    trailing) and strip it out. Returns (remaining_tokens, repeat_type or
    None) — repeat_type is lowercased and NOT validated here; the caller
    checks it against _REPEAT_TYPES before creating anything, so a typoed
    flag fails cleanly instead of starting an unscheduled rollcall."""
    remaining = []
    repeat_type = None
    for tok in tokens:
        m = _REPEAT_FLAG_RE.match(tok)
        if m and repeat_type is None:
            repeat_type = m.group(1).lower()
        else:
            remaining.append(tok)
    return remaining, repeat_type


async def _apply_repeat_flag(cid: int, rc, repeat_type: str, admin_user_id: int, admin_name: str):
    """Create/refresh a template from `rc`'s settings (title, limit,
    location, fee — same fields /repeat already clones) and schedule it to
    recur on rc's own weekday/day-of-month and time, so it repeats going
    forward with zero further admin action. Returns a confirmation string,
    or None if scheduling failed — best-effort: a scheduling failure must
    not undo the rollcall that's already been created and announced, so
    this never raises past its own try/except.

    Template name is a slug of the title. If a template with that name
    already exists, NOTHING is written: it used to be upserted, which
    silently rewrote the group's own template (e.g. the weekly "friday-
    football") with this one game's title/limit/location/fee and moved its
    schedule. The rollcall still runs; the reply says why it won't repeat
    and how to repeat the existing template instead. Same rule as
    save_as_template (services/templates.check_new_template_name).
    """
    try:
        tz = pytz.timezone(rc.timezone)
    except Exception:
        tz = pytz.timezone("Asia/Kolkata")
    now = datetime.now(tz)

    slug = re.sub(r"[^a-z0-9]+", "-", (rc.title or "").lower()).strip("-")[:40] or "repeat"

    from services import templates as templates_svc

    try:
        existing = templates_svc.get_template(cid, slug)
    except Exception:
        logging.exception("[repeat] template lookup failed for chat %s", cid)
        return None
    if existing is not None:
        return (f"🔁 Not set to repeat: a template named '{slug}' already exists, "
                "and it was left unchanged. To repeat that template, use "
                f"/schedule_template {slug} …; to repeat this game as it is, start it "
                "with a different title.")

    try:
        templates_svc.upsert_template(
            cid, slug, admin_user_id, admin_name,
            title=rc.title, limit=rc.inListLimit or None,
            location=rc.location or None, fee=rc.event_fee or None,
        )
        sched_kwargs = {"recurrence_type": repeat_type, "schedule_time": now.strftime("%H:%M")}
        if repeat_type == "monthly":
            sched_kwargs["monthly_day"] = now.day
        else:
            sched_kwargs["schedule_day"] = now.strftime("%A").lower()
        # The rollcall just started by hand IS today's occurrence — without
        # fired_today the scheduler opened a second one a minute later.
        templates_svc.set_schedule(cid, slug, admin_user_id, admin_name, fired_today=True, **sched_kwargs)
    except Exception:
        logging.exception("[repeat] failed to schedule recurring template for chat %s", cid)
        return None

    when = ("every day" if repeat_type == "daily"
            else f"on day {now.day} of the month" if repeat_type == "monthly"
            else f"every {now.strftime('%A')} ({repeat_type})")
    return f"🔁 Repeats {when} at {now.strftime('%H:%M')} {tz.zone} — manage with /schedules."


# ── /start_roll_call ──────────────────────────────────────────────────────────

@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/start_roll_call")
@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/src")
async def start_roll_call(message):
    cid = message.chat.id
    msg = message.text

    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")

        arr = msg.split(" ")
        title_tokens, repeat_type = _extract_repeat_flag(arr[1:])
        if repeat_type and repeat_type not in _REPEAT_TYPES:
            raise incorrectParameter(
                f"'{repeat_type}' isn't a valid repeat type. Use: " + ", ".join(sorted(_REPEAT_TYPES))
            )
        title = ' '.join(title_tokens) if title_tokens else None

        # Creating a rollcall shifts the numbering every other command
        # addresses lists by, so it has to serialise with votes and /erc
        # like every other mutation (CLAUDE.md).
        async with manager.get_chat_write_lock(cid):
            result = await rollcalls_svc.start_rollcall(
                cid, title,
                message.from_user.id, message.from_user.first_name,
                message.from_user.username,
            )
        rc_number_1based = result["number"]
        rc = manager.get_rollcall(cid, result["rc_index"])
        markup = await get_status_keyboard(rc_number_1based, cid)
        text = _build_panel_text(rc, rc_number_1based)
        sent = await bot.send_message(message.chat.id, text, reply_markup=markup)
        record_panel(cid, rc_number_1based, rc, sent.message_id, drawn=(text, markup))

        if repeat_type:
            repeat_msg = await _apply_repeat_flag(
                cid, rc, repeat_type, message.from_user.id,
                message.from_user.first_name or message.from_user.username or "Admin",
            )
            if repeat_msg:
                await bot.send_message(cid, repeat_msg)

        # What's not set yet (time/location/fee) — once, here. It also
        # carries the old dues "set the ground cost" nudge.
        await post_setup_note(cid, rc_number_1based)

    except Exception as e:
        await reply_error(cid, e)


# ── /repeat ───────────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/repeat")
@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/rpt")
async def repeat_roll_call(message):
    """Clone the last ended rollcall's settings (title, fee, location, limit) into a new one."""
    cid = message.chat.id
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")

        _tokens, repeat_type = _extract_repeat_flag(message.text.split(" ")[1:])
        if repeat_type and repeat_type not in _REPEAT_TYPES:
            raise incorrectParameter(
                f"'{repeat_type}' isn't a valid repeat type. Use: " + ", ".join(sorted(_REPEAT_TYPES))
            )

        last = db.get_latest_ended_rollcall(cid)
        if not last:
            raise incorrectParameter(
                "No previous rollcall found to repeat. Start one with /src <title>."
            )

        # Creating a rollcall shifts the numbering every other command
        # addresses lists by, so it has to serialise with votes and /erc
        # like every other mutation (CLAUDE.md).
        async with manager.get_chat_write_lock(cid):
            result = await rollcalls_svc.start_rollcall(
                cid, last.get("title"),
                message.from_user.id, message.from_user.first_name,
                message.from_user.username,
            )
        rc_number_1based = result["number"]
        rc = manager.get_rollcall(cid, result["rc_index"])

        # Apply cloned settings before building the panel so it shows them
        cloned = []
        if last.get("in_list_limit"):
            rc.inListLimit = last["in_list_limit"]
            cloned.append(f"limit {last['in_list_limit']}")
        if last.get("location"):
            rc.location = last["location"]
            cloned.append(f"location {last['location']}")
        if last.get("event_fee"):
            rc.event_fee = last["event_fee"]
            cloned.append(f"fee {last['event_fee']}")
        rc.save()

        markup = await get_status_keyboard(rc_number_1based, cid)
        text = _build_panel_text(rc, rc_number_1based)
        sent = await bot.send_message(cid, text, reply_markup=markup)
        record_panel(cid, rc_number_1based, rc, sent.message_id, drawn=(text, markup))

        if cloned and not manager.get_shh_mode(cid):
            await bot.send_message(
                cid,
                f"🔁 Repeated from last game — carried over: {', '.join(cloned)}",
            )

        if repeat_type:
            repeat_msg = await _apply_repeat_flag(
                cid, rc, repeat_type, message.from_user.id,
                message.from_user.first_name or message.from_user.username or "Admin",
            )
            if repeat_msg:
                await bot.send_message(cid, repeat_msg)

        await post_setup_note(cid, rc_number_1based)
    except Exception as e:
        await reply_error(cid, e)


# ── /end_roll_call ────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/end_roll_call")
@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/erc")
async def end_roll_call(message):
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")
        cid = message.chat.id
        pmts = message.text.split(" ")[1:]
        rc_number = 0
        # ::N in any position — "/erc ::2 played" must end #2, not #1 (with
        # "played" it ends at once, with no question to catch the slip).
        nidx = next((i for i, p in enumerate(pmts) if p.startswith("::")), None)
        if nidx is not None:
            try:
                rc_number = int(pmts[nidx][2:]) - 1
                del pmts[nidx]
            except Exception:
                raise incorrectParameter("The RollCallnumber must be a positive integer")
            if rc_number < 0:
                raise incorrectParameter("The RollCallnumber must be a positive integer")
        # "/erc played" — the admin already says the game happened: no question.
        played = any(p.lower() == "played" for p in pmts)

        if not played:
            # Before its set time, or no time at all, the game may not have
            # happened: ask Played / Cancelled / Keep open instead of
            # recording attendance for a game called off (services.rollcalls.
            # end_question). The buttons act on the rollcall by db id.
            ensure_rc_number(cid, rc_number, manager)
            rc = manager.get_rollcall(cid, rc_number)
            question = rollcalls_svc.end_question_text(rc)
            if question:
                markup = await get_end_question_keyboard(rc_number + 1, _rc_db_id(rc))
                await bot.send_message(cid, question, reply_markup=markup)
                return

        async with manager.get_chat_write_lock(cid):
            ensure_rc_number(cid, rc_number, manager)
            rc = manager.get_rollcall(cid, rc_number)
            ended_number = rc_number + 1
            ended_by = message.from_user.first_name or message.from_user.username or "someone"

            # Capture finish text before the service removes the rollcall
            finish_text = rc.finishList().replace("__RCID__", str(ended_number))
            finish_text = f"{finish_text}\n\n🎉 Ended by {ended_by}"

            # One-line summary appended to finish text
            _in_n = len(rc.inList)
            _out_n = len(rc.outList)
            _maybe_n = len(rc.maybeList)
            _medals = ["🥇", "🥈", "🥉"]
            _top = [u.name for u in rc.inList[:3]]
            _top_str = "  ".join(f"{_medals[i]} {_top[i]}" for i in range(len(_top)))
            finish_text += f"\n\n📊 {_in_n} IN · {_out_n} OUT · {_maybe_n} MAYBE"
            if _top_str:
                finish_text += f"\n{_top_str}"

            result = await rollcalls_svc.end_rollcall(
                cid, rc_number,
                message.from_user.id, message.from_user.first_name,
                message.from_user.username,
            )
            retired = _close_panel_bookkeeping(cid, ended_number, result, result.get("rc_db_id"))

        # Announce after releasing the lock — see _close_panel_bookkeeping.
        # Best-effort: the rollcall is closed; a summary Telegram won't take
        # must not also cost the ghost prompt and button removal below.
        await best_effort(send_long(cid, finish_text), "end summary", cid)
        await _post_end_cleanup(cid, ended_number, result, rc_title=rc.title, retired=retired)
    except Exception as e:
        await reply_error(message, e)


# ── /cancel_roll_call (/xrc) ──────────────────────────────────────────────────

@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/cancel_roll_call")
@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/xrc")
async def cancel_roll_call(message):
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")
        cid = message.chat.id
        pmts = message.text.split(" ")[1:]
        rc_number = 0
        if len(pmts) > 0 and "::" in pmts[-1]:
            try:
                rc_number = int(pmts[-1].replace("::", "")) - 1
                del pmts[-1]
            except Exception:
                raise incorrectParameter("The RollCallnumber must be a positive integer")
        reason = " ".join(pmts).strip() or None

        async with manager.get_chat_write_lock(cid):
            ensure_rc_number(cid, rc_number, manager)
            rc = manager.get_rollcall(cid, rc_number)
            ended_number = rc_number + 1
            cancelled_by = message.from_user.first_name or message.from_user.username or "someone"

            result = await rollcalls_svc.cancel_rollcall(
                cid, rc_number,
                message.from_user.id, message.from_user.first_name,
                message.from_user.username,
                reason=reason,
            )
            retired = _close_panel_bookkeeping(cid, ended_number, result,
                                               (result.get("cancelled") or {}).get("id"))

        # Announce after releasing the lock — see _close_panel_bookkeeping.
        reason_part = f" — {_esc_md(reason)}" if reason else ""
        await best_effort(bot.send_message(
            cid,
            f"❌ *{_esc_md(rc.title)}* has been cancelled by {_esc_md(cancelled_by)}{reason_part}.\n"
            "No attendance was recorded.",
            parse_mode="Markdown",
        ), "cancel notice", cid)
        await _post_cancel_cleanup(cid, ended_number, result, retired=retired)
    except Exception as e:
        await reply_error(message, e)


# ── /set_title ────────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/set_title")
@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/st")
async def set_title(message):
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")
        elif len(message.text.split(" ")) <= 1:
            await bot.send_message(message.chat.id, "Input title is missing")
            return

        cid = message.chat.id
        msg = message.text
        pmts = msg.split(" ")[1:]
        rc_number = 0

        if len(pmts) > 0 and "::" in pmts[-1]:
            try:
                rc_number = int(pmts[-1].replace("::", "")) - 1
                del pmts[-1]
            except Exception:
                raise incorrectParameter("The rollcall number must be a positive integer")

            ensure_rc_number(cid, rc_number, manager)

        title = " ".join(pmts)
        if not title.strip():
            await bot.send_message(message.chat.id, "Input title is missing")
            return

        # Renaming rewrites the rollcall row a concurrent vote is also
        # writing to.
        async with manager.get_chat_write_lock(cid):
            result = rollcalls_svc.set_title(
                cid, rc_number, title,
                message.from_user.id, message.from_user.first_name,
            )
        rc = manager.get_rollcall(cid, rc_number)

        if not manager.get_shh_mode(cid):
            await bot.send_message(cid, "The roll call title is set to: " + result["title"])

        await _update_panel(cid, rc_number + 1, rc)

    except Exception as e:
        await reply_error(message, e)


# ── /panel ────────────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/panel")
async def show_panel(message):
    try:
        cid = message.chat.id

        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")

        pmts = message.text.split(" ")[1:]
        rc_number = 0

        if len(pmts) > 0 and "::" in pmts[-1]:
            try:
                rc_number = int(pmts[-1].replace("::", "")) - 1
                del pmts[-1]
            except Exception:
                raise incorrectParameter("The rollcall number must be a positive integer")

        ensure_rc_number(cid, rc_number, manager)

        rc = manager.get_rollcall(cid, rc_number)
        text = _build_panel_text(rc, rc_number + 1)
        markup = await get_status_keyboard(rc_number + 1, cid)

        sent = await bot.send_message(cid, text, reply_markup=markup)
        record_panel(cid, rc_number + 1, rc, sent.message_id, drawn=(text, markup))

    except Exception as e:
        await reply_error(message, e)


# ── btn_* callback handler ────────────────────────────────────────────────────

def reconf_callback(choice: str, rc_index: int, user_id: int, rc_id) -> str:
    """reconf_<in|out>_<index>_<uid>[_<rollcall db id>] — the ghost
    re-confirmation buttons. The id is what the confirm acts on (see
    handlers/ghost.py); the index is kept for prompts posted before it."""
    base = f"reconf_{choice}_{rc_index}_{user_id}"
    return f"{base}_{rc_id}" if rc_id else base


async def _resolve_legacy_panel(call, cid: int, rc_number: int):
    """0-based index for a panel posted before buttons carried the rollcall's
    db id (btn_<action>_<N>), or None after answering the tap.

    Position is all such a button knows, and position is exactly what drifts.
    The tapped message's own id is the tie-breaker: if it is the recorded
    panel of an open rollcall, act on THAT one whatever its number is now; if
    it is the recorded panel of a rollcall that has since closed, refuse
    rather than act on whichever rollcall took its number. Only a message we
    have no record of falls back to the old by-position behaviour.
    """
    rollcalls = manager.get_rollcalls(cid)
    msg_id = getattr(call.message, "message_id", None)
    if isinstance(msg_id, int):
        for i, r in enumerate(rollcalls):
            if getattr(r, "panel_msg_id", None) == msg_id:
                return i
        try:
            closed = db.is_closed_rollcall_panel(cid, msg_id)
        except Exception:
            closed = False
        if closed:
            await _refuse_closed_panel(call, cid)
            return None
    if rc_number < 1 or rc_number > len(rollcalls):
        await bot.answer_callback_query(call.id, "Invalid rollcall!")
        return None
    return rc_number - 1


async def _refuse_closed_panel(call, cid: int) -> None:
    """A tap on a panel whose rollcall has closed: say so, and take the dead
    buttons away so nobody else taps them."""
    try:
        await bot.answer_callback_query(call.id, "This rollcall has already closed.", show_alert=True)
    except Exception:
        logging.warning("closed-panel answer failed (chat=%s)", cid, exc_info=True)
    await safe_edit_markup(cid, call.message.message_id, reply_markup=None)

# NOTE: the @callback_query_handler decorator lives on callback_handler (the
# single-arg dispatcher further down), NOT on these _cb_* helpers — telebot
# invokes handlers as fn(call), so registering a multi-arg helper breaks every
# panel button with a TypeError swallowed inside telebot's dispatch.

async def _cb_vote(call, cid: int, rc_number: int, rc, action: str) -> None:
    """btn_{in,out,maybe}_{rc_number}_{rc_id} — vote dispatch, ghost
    reconfirmation gate, waitlist/promotion announcements, and panel refresh.

    `rc` is the rollcall the tapped panel belongs to; every step below goes
    by its db id, never by position, so a vote racing /erc lands in this
    rollcall or nowhere — not in whichever one slid into its number."""
    rc_id = _rc_db_id(rc)
    if _is_rate_limited(cid, call.from_user.id):
        await bot.answer_callback_query(call.id, "You're voting too fast — please wait a moment.")
        return
    _username = call.from_user.username or None
    if not _username:
        _spawn(warn_no_username(cid, call.from_user.first_name))
    _first_name = _get_display_name(call.from_user)

    try:
        # Ghost reconfirmation check for IN votes (uses service helper)
        if action == "in":
            from bot_state import _pending_reconf
            reconf = voting_svc.check_ghost_reconfirmation_needed(
                cid, call.from_user.id, rc_number - 1, rollcall_id=rc_id)
            if reconf["needed"]:
                key = (cid, call.from_user.id, rc_id)
                if _pending_live(_pending_reconf, key):
                    await bot.answer_callback_query(call.id, "You already have a pending confirmation — please use the earlier buttons.")
                    return
                _pending_reconf[key] = {
                    'rc_number': rc_number - 1,
                    'rc_db_id': rc_id,
                    'comment': '',
                    '_ts': datetime.now().timestamp(),
                }
                ghost_markup = InlineKeyboardMarkup(row_width=2)
                ghost_markup.add(
                    InlineKeyboardButton("✅ Yes, I'll be there!", callback_data=reconf_callback("in", rc_number - 1, call.from_user.id, rc_id)),
                    InlineKeyboardButton("❌ I'm out", callback_data=reconf_callback("out", rc_number - 1, call.from_user.id, rc_id)),
                )
                _user_obj = User(_first_name, _username, call.from_user.id, [])
                await best_effort(bot.answer_callback_query(call.id, "Please confirm below"), "tap answer", cid)
                sent = await best_effort(bot.send_message(
                    cid,
                    f"👻 *Warning:* {format_mention_with_name_md(_user_obj)}, you've ghosted *{reconf['ghost_count']}* session(s) before.\n"
                    f"⚠️ Absent Limit: *{reconf['absent_limit']}*\n\n"
                    f"Are you committing to be at *{_esc_md(reconf['rollcall_title'])}*?",
                    parse_mode="Markdown",
                    reply_markup=ghost_markup
                ), "ghost confirmation", cid)
                if not sent:
                    # No question on screen: let the next tap ask again.
                    _pending_reconf.pop(key, None)
                return

        if action == "in":
            svc_result = await voting_svc.vote_in(cid, call.from_user.id, _first_name, _username, rc_number=rc_number - 1, rollcall_id=rc_id)
        elif action == "out":
            svc_result = await voting_svc.vote_out(cid, call.from_user.id, _first_name, _username, rc_number=rc_number - 1, rollcall_id=rc_id)
        else:
            svc_result = await voting_svc.vote_maybe(cid, call.from_user.id, _first_name, _username, rc_number=rc_number - 1, rollcall_id=rc_id)
    except alreadyInList as e:
        await bot.answer_callback_query(call.id, str(e) or "You're already in this status!")
        return
    except rollCallClosed:
        await _refuse_closed_panel(call, cid)
        return

    # The service resolved the rollcall by id inside the lock and reports
    # where it is NOW. The lock is released again, so a concurrent /erc
    # could have closed it since — re-find it by id for the panel refresh.
    rc_number = svc_result["rc_number_1based"]
    idx = find_rollcall_index(cid, rc_id, manager) if rc_id else rc_number - 1
    rc = manager.get_rollcall(cid, idx) if idx is not None else None
    if rc is None:
        logging.warning(
            "Rollcall #%s in chat %s vanished between vote and panel refresh",
            rc_number, cid,
        )
        await bot.answer_callback_query(call.id, "Vote recorded, but this rollcall has since ended.")
        return
    rc_number = idx + 1
    user_d = svc_result["user"]
    user_id_v = user_d["user_id"]
    user_name_v = user_d["name"]
    user_uname_v = user_d.get("username")

    # The vote is saved: every Telegram call below is best_effort, so a 429
    # during a burst is logged instead of surfacing as a failed vote.
    if svc_result["action"] == "waitlisted":
        await best_effort(bot.answer_callback_query(call.id, "Event max limit reached, added to waitlist"),
                          "tap answer", cid)
        if not manager.get_shh_mode(cid):
            if isinstance(user_id_v, int):
                _u = User(user_name_v, user_uname_v, user_id_v, [])
                await best_effort(bot.send_message(
                    cid,
                    f"{voter_name_md(_u)} → WAITING for '{_esc_md(rc.title)}' (ID: {rc_number})",
                    parse_mode="Markdown",
                ), "waitlist announcement", cid)
            else:
                await best_effort(bot.send_message(cid, f"{user_name_v} → WAITING for '{rc.title}' (ID: {rc_number})"),
                                  "waitlist announcement", cid)
    else:
        await best_effort(bot.answer_callback_query(call.id, "Status updated"), "tap answer", cid)
        if not manager.get_shh_mode(cid):
            label = {"in": "IN", "out": "OUT", "maybe": "MAYBE"}[action]
            if isinstance(user_id_v, int):
                _u = User(user_name_v, user_uname_v, user_id_v, [])
                await best_effort(bot.send_message(
                    cid,
                    f"{voter_name_md(_u)} → {label} for '{_esc_md(rc.title)}' (ID: {rc_number})",
                    parse_mode="Markdown",
                ), "vote announcement", cid)
            else:
                await best_effort(bot.send_message(cid, f"{user_name_v} → {label} for '{rc.title}' (ID: {rc_number})"),
                                  "vote announcement", cid)

    promoted = svc_result.get("promoted")
    if promoted and action in ("out", "maybe"):
        from handlers.promotion import announce_one
        await best_effort(announce_one(cid, promoted, rc.title, rc_number, rc), "promotion notice", cid)

    # The tapped message is the panel to redraw (as before); going through
    # _update_panel means a burst of taps is coalesced and paced exactly
    # like a burst of /in commands. Its position is looked up NOW — the
    # sends above may have waited out a rate limit while another rollcall
    # closed and this one was renumbered.
    idx = find_rollcall_index(cid, rc_id, manager) if rc_id else rc_number - 1
    if idx is not None:
        _panel_msg_ids[(cid, idx + 1)] = call.message.message_id
        await best_effort(_update_panel(cid, idx + 1, rc), "panel refresh", cid)


async def _cb_lists_menu(call, cid: int, rc_number: int, rc) -> None:
    """btn_lists_{rc_number} — show the lists submenu (wi/wo/wm/ww buttons)."""
    await bot.answer_callback_query(call.id)
    markup = await get_lists_keyboard(rc_number, _rc_db_id(rc))
    try:
        await bot.edit_message_text("Select list:", cid, call.message.message_id, reply_markup=markup)
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            logging.warning("Lists menu edit failed (chat=%s msg=%s): %s", cid, call.message.message_id, e)


async def _cb_list_view(call, cid: int, rc_number: int, rc, action: str) -> None:
    """btn_{wi,wo,wm,ww}_{rc_number} — render one specific list in place."""
    await bot.answer_callback_query(call.id)
    if action == "wi":
        text = rc.inListText()
    elif action == "wo":
        text = rc.outListText()
    elif action == "wm":
        text = rc.maybeListText()
    else:
        text = rc.waitListText()
    try:
        await bot.edit_message_text(
            text if text.strip() else "List is empty.",
            cid, call.message.message_id,
            reply_markup=await get_lists_keyboard(rc_number, _rc_db_id(rc)),
        )
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            logging.warning("List view edit failed (chat=%s msg=%s): %s", cid, call.message.message_id, e)


async def _cb_status(call, cid: int, rc_number: int, rc) -> None:
    """btn_status_{rc_number} — back to the main panel."""
    await bot.answer_callback_query(call.id)
    text = _build_panel_text(rc, rc_number)
    markup = await get_status_keyboard(rc_number, cid)
    try:
        await bot.edit_message_text(text, cid, call.message.message_id, reply_markup=markup)
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            logging.warning("Status edit failed (chat=%s msg=%s): %s", cid, call.message.message_id, e)


async def _cb_refresh(call, cid: int, rc_number: int, rc) -> None:
    """btn_refresh_{rc_number} — re-render the main panel in place."""
    await bot.answer_callback_query(call.id, "Refreshed")
    text = _build_panel_text(rc, rc_number)
    markup = await get_status_keyboard(rc_number, cid)
    try:
        await bot.edit_message_text(text, cid, call.message.message_id, reply_markup=markup)
        record_panel(cid, rc_number, rc, call.message.message_id, persist=False, drawn=(text, markup))
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            logging.warning("Refresh edit failed (chat=%s msg=%s): %s", cid, call.message.message_id, e)


async def _cb_end_prompt(call, cid: int, rc_number: int, rc) -> None:
    """btn_end_{rc_number} — show the "are you sure?" end-rollcall confirmation."""
    if not await is_chat_admin(cid, call.from_user.id):
        await bot.answer_callback_query(call.id, "⛔ Only admins can end rollcalls", show_alert=True)
        return
    await bot.answer_callback_query(call.id)
    question = rollcalls_svc.end_question_text(rc)
    if question:
        # The game may not have happened yet — ask Played / Cancelled first.
        markup = await get_end_question_keyboard(rc_number, _rc_db_id(rc), keep_action="endcancel")
        try:
            await bot.edit_message_text(question, cid, call.message.message_id, reply_markup=markup)
        except Exception as e:
            if "message is not modified" not in str(e).lower():
                logging.warning("End-question edit failed (chat=%s msg=%s): %s",
                                cid, call.message.message_id, e)
        return
    markup = await get_end_confirm_keyboard(rc_number, _rc_db_id(rc))
    # Auto-started rollcalls + /src with no args can leave rc.title empty
    # or "<Empty>". Show a sensible label instead of "''" in the prompt.
    if rc.title and rc.title != "<Empty>":
        rc_label = f"'{rc.title}'"
    else:
        rc_label = "this rollcall"
    try:
        await bot.edit_message_text(
            f"Are you sure you want to end {rc_label} (ID: {rc_number})?",
            cid, call.message.message_id, reply_markup=markup,
        )
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            logging.warning("End-confirm edit failed (chat=%s msg=%s): %s", cid, call.message.message_id, e)


async def _cb_end_confirm(call, cid: int, rc_number: int, rc) -> None:
    """btn_endconfirm_{rc_number} — actually end the rollcall: finish list,
    stats/renumbering, ghost-check prompt, panel re-posting."""
    if not await is_chat_admin(cid, call.from_user.id):
        await bot.answer_callback_query(call.id, "⛔ Only admins can end rollcalls", show_alert=True)
        return

    # Re-find THIS rollcall by db id inside the lock. Re-fetching by
    # position instead (as this did) ended whichever rollcall had slid into
    # #N while the "are you sure?" prompt sat there — the one action here
    # with no undo.
    rc_id = _rc_db_id(rc)
    # Close it under the lock; announce once the lock is released, so no vote
    # in this chat waits on a Telegram send (see _close_panel_bookkeeping).
    async with manager.get_chat_write_lock(cid):
        idx = find_rollcall_index(cid, rc_id, manager) if rc_id else rc_number - 1
        rc = manager.get_rollcall(cid, idx) if idx is not None else None
        if rc is not None:
            rc_number = idx + 1
            ended_by = call.from_user.first_name or call.from_user.username or "someone"
            ended_number = rc_number

            # Capture finish text before the service removes the rollcall.
            try:
                final_text = rc.finishList().replace("__RCID__", str(rc_number))
                final_text = f"{final_text}\n\n🎉 Ended by {ended_by}"
            except Exception:
                logging.exception(f"Failed to build finish list for rollcall #{rc_number}")
                final_text = f"Rollcall #{rc_number} ended by {ended_by}."

            result = await rollcalls_svc.end_rollcall(
                cid, rc_number - 1,
                call.from_user.id, ended_by,
                getattr(call.from_user, "username", None),
            )
            retired = _close_panel_bookkeeping(cid, ended_number, result, result.get("rc_db_id"))

    if rc is None:
        await bot.answer_callback_query(call.id, "Rollcall already ended.")
        await safe_edit_markup(cid, call.message.message_id, reply_markup=None)
        return

    # The rollcall is closed: from here every Telegram call is best-effort,
    # so one refused message can't skip the rest or report a failed end.
    await best_effort(bot.answer_callback_query(call.id, "Rollcall ended"), "tap answer", cid)

    # Replace the "Are you sure?" prompt in-place with the finish list.
    from utils.text import split_for_telegram
    first, *more = split_for_telegram(final_text)
    try:
        await bot.edit_message_text(
            first, cid, call.message.message_id, reply_markup=None,
        )
        for piece in more:
            await best_effort(bot.send_message(cid, piece), "end summary", cid)
    except Exception:
        logging.exception(f"Failed to edit end-confirm message for chat {cid}")
        try:
            await bot.edit_message_reply_markup(cid, call.message.message_id, reply_markup=None)
        except Exception:
            pass  # cosmetic (clear stale buttons); already logged above, and the real finish-list content is sent unconditionally next
        try:
            await send_long(cid, final_text)
        except Exception:
            logging.exception(f"Failed to send finish list for chat {cid}")

    # The rest — other copies of the panel, milestones, the settle reminder
    # (dues groups) or the late / no-show review, renumbering — is exactly
    # what /erc does: one shared tail, so the panel's End (and the /erc
    # question's "Played", which comes here) can't drift from /erc again.
    # This message (the panel or the question) was already rewritten above.
    await _post_end_cleanup(
        cid, ended_number, result, rc_title=rc.title,
        retired=None if retired == call.message.message_id else retired,
    )


async def _cb_end_cancel(call, cid: int, rc_number: int, rc) -> None:
    """btn_endcancel_{rc_number} — dismiss the end-confirmation, back to panel."""
    await bot.answer_callback_query(call.id, "Kept open")
    text = _build_panel_text(rc, rc_number)
    markup = await get_status_keyboard(rc_number, cid)
    try:
        await bot.edit_message_text(text, cid, call.message.message_id, reply_markup=markup)
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            logging.warning("Endcancel edit failed (chat=%s msg=%s): %s", cid, call.message.message_id, e)


async def _cb_end_keep(call, cid: int, rc_number: int, rc) -> None:
    """btn_endkeep — "Keep it open" on the question /erc posted: close the
    question, leave the rollcall alone. Admin-only, like the question's
    other buttons — a member must not dismiss the admin's question."""
    if not await is_chat_admin(cid, call.from_user.id):
        await bot.answer_callback_query(call.id, "⛔ Only admins can end rollcalls", show_alert=True)
        return
    await bot.answer_callback_query(call.id, "Kept open")
    label = f"'{rc.title}'" if rc.title and rc.title != "<Empty>" else f"Rollcall #{rc_number}"
    await safe_edit_text(cid, call.message.message_id, f"↩️ {label} is still open.")


async def _cb_cancelrc_prompt(call, cid: int, rc_number: int, rc) -> None:
    """btn_cancelrc_{rc_number} — show the "are you sure?" cancel confirmation.

    Mirrors _cb_end_prompt, but the wording makes clear this records no
    stats at all — it's for a session that didn't happen, not one ending
    normally.
    """
    if not await is_chat_admin(cid, call.from_user.id):
        await bot.answer_callback_query(call.id, "⛔ Only admins can cancel rollcalls", show_alert=True)
        return
    await bot.answer_callback_query(call.id)
    markup = await get_cancelrc_confirm_keyboard(rc_number, _rc_db_id(rc))
    rc_label = f"'{rc.title}'" if rc.title and rc.title != "<Empty>" else "this rollcall"
    try:
        await bot.edit_message_text(
            f"Cancel {rc_label} (ID: {rc_number})? No stats will be recorded — use this "
            "for a session that didn't happen (rain, too few players, etc.), not one that just ended.",
            cid, call.message.message_id, reply_markup=markup,
        )
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            logging.warning("Cancelrc-confirm edit failed (chat=%s msg=%s): %s", cid, call.message.message_id, e)


async def _cb_cancelrc_dismiss(call, cid: int, rc_number: int, rc) -> None:
    """btn_canceldismiss_{rc_number} — dismiss the cancel-confirmation, back to panel."""
    await bot.answer_callback_query(call.id, "Dismissed")
    text = _build_panel_text(rc, rc_number)
    markup = await get_status_keyboard(rc_number, cid)
    try:
        await bot.edit_message_text(text, cid, call.message.message_id, reply_markup=markup)
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            logging.warning("Canceldismiss edit failed (chat=%s msg=%s): %s", cid, call.message.message_id, e)


async def _cb_cancelrc_yes(call, cid: int, rc_number: int, rc) -> None:
    """btn_cancelyes_{rc_number} — confirmed; ask for an optional reason
    before actually cancelling. The next free-text reply from this admin, or
    the Skip button, finishes the job via _execute_cancel."""
    if not await is_chat_admin(cid, call.from_user.id):
        await bot.answer_callback_query(call.id, "⛔ Only admins can cancel rollcalls", show_alert=True)
        return
    rc_db_id = getattr(rc, "db_id", None) or getattr(rc, "id", None)
    _prune_pending(_pending_cancel_reason)
    _pending_cancel_reason[(cid, call.from_user.id)] = {
        "rc_db_id": rc_db_id, "title": rc.title, "message_id": call.message.message_id,
        "_ts": datetime.now().timestamp(),
    }
    await bot.answer_callback_query(call.id)
    skip_markup = await get_cancelrc_skip_keyboard(rc_number, rc_db_id)
    try:
        await bot.edit_message_text(
            "✏️ Why was it cancelled? (optional) Tap a reason, reply with your own, or tap Skip.",
            cid, call.message.message_id, reply_markup=skip_markup,
        )
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            logging.warning("Cancel-reason prompt edit failed (chat=%s msg=%s): %s", cid, call.message.message_id, e)


async def _execute_cancel(cid: int, actor, pending: dict, message_id: int, reason: str | None) -> None:
    """Shared tail for both post-confirm paths (typed reason, or Skip tap).

    Re-resolves the rollcall by rc_db_id rather than trusting any rc_number
    captured earlier — time has passed waiting for the reply, and another
    admin could have ended or cancelled a different rollcall in the meantime,
    shifting numbers.
    """
    if not pending:
        return
    rc_db_id = pending.get("rc_db_id")
    actor_name = actor.first_name or actor.username or "someone"

    # Cancel under the lock; announce after releasing it (see
    # _close_panel_bookkeeping) so no vote waits on a Telegram send.
    async with manager.get_chat_write_lock(cid):
        rollcalls = manager.get_rollcalls(cid)
        idx = next(
            (i for i, r in enumerate(rollcalls)
             if (getattr(r, "db_id", None) or getattr(r, "id", None)) == rc_db_id),
            None,
        )
        if idx is not None:
            ended_number = idx + 1
            result = await rollcalls_svc.cancel_rollcall(
                cid, idx, actor.id, actor_name, getattr(actor, "username", None),
                reason=reason,
            )
            retired = _close_panel_bookkeeping(cid, ended_number, result,
                                               (result.get("cancelled") or {}).get("id"))

    if idx is None:
        try:
            await bot.edit_message_text(
                "That rollcall is no longer open — nothing to cancel.",
                cid, message_id, reply_markup=None,
            )
        except Exception:
            pass
        return

    reason_part = f" — {_esc_md(reason)}" if reason else ""
    final_text = (
        f"❌ *{_esc_md(pending.get('title') or 'Rollcall')}* has been cancelled "
        f"by {_esc_md(actor_name)}{reason_part}.\nNo attendance was recorded."
    )
    try:
        await bot.edit_message_text(final_text, cid, message_id, reply_markup=None, parse_mode="Markdown")
    except Exception:
        logging.exception(f"Failed to edit cancel-confirm message for chat {cid}")
        try:
            await bot.send_message(cid, final_text, parse_mode="Markdown")
        except Exception:
            logging.exception(f"Failed to send cancel result for chat {cid}")

    await _post_cancel_cleanup(cid, ended_number, result, retired=retired)


async def _cb_cancelrc_skip(call, cid: int, reason: str | None = None, rc_id=None) -> None:
    """btn_cancelskip_{rc_number} — skip the optional reason, cancel now.
    btn_cancelwhy<code> — the same with a one-tap reason (CANCEL_REASONS).

    The pending cancel is kept per (chat, admin) and holds the LAST rollcall
    that admin chose Cancelled on; the button names its own. If they differ
    (two questions open, Cancelled tapped on both), refuse — otherwise a tap
    on #1's reason would cancel #2."""
    held = _pending_cancel_reason.get((cid, call.from_user.id))
    if held and rc_id is not None and held.get("rc_db_id") != rc_id:
        await bot.answer_callback_query(
            call.id, "This prompt is for another rollcall — tap 🚫 Cancelled on it again.",
            show_alert=True)
        return
    pending = _pending_cancel_reason.pop((cid, call.from_user.id), None)
    if pending is None:
        # Another admin's prompt, or one that has expired — say so rather
        # than a silent no-op.
        await bot.answer_callback_query(
            call.id, "Only the admin who chose Cancelled can finish this — or it has expired.",
            show_alert=True)
        return
    await bot.answer_callback_query(call.id)
    await _execute_cancel(cid, call.from_user, pending, call.message.message_id, reason=reason)


@bot.message_handler(func=lambda m: (
    m.from_user is not None
    and m.text is not None
    and not m.text.startswith("/")
    and _pending_live(_pending_cancel_reason, (m.chat.id, m.from_user.id))
))
async def cancel_reason_reply(message):
    """Free-text reply to the "reason for cancelling?" prompt — consumed
    once, same mechanism as _pending_subsidy_input / _pending_payment_input."""
    try:
        cid = message.chat.id
        uid = message.from_user.id
        pending = _pending_cancel_reason.pop((cid, uid), None)
        if not pending:
            return
        reason = message.text.strip() or None
        await _execute_cancel(cid, message.from_user, pending, pending["message_id"], reason=reason)
    except Exception as e:
        await reply_error(message, e)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("btn_"))
async def callback_handler(call):
    try:
        raw_data = call.data or ""
        cid = call.message.chat.id

        data = raw_data.split("_")
        if len(data) not in (3, 4) or data[0] != "btn":
            await bot.answer_callback_query(call.id, "Invalid action")
            return

        action = data[1]

        try:
            rc_number = int(data[2])
            rc_id = int(data[3]) if len(data) == 4 else None
        except ValueError:
            await bot.answer_callback_query(call.id, "Invalid rollcall number")
            return

        if action == "cancelskip":
            # Acts on the rollcall stashed by btn_cancelyes (by db id), not
            # on anything in this button — and must still answer after that
            # rollcall closed.
            await _cb_cancelrc_skip(call, cid, rc_id=rc_id)
            return
        if action.startswith("cancelwhy"):
            await _cb_cancelrc_skip(call, cid, reason=CANCEL_REASONS.get(action[len("cancelwhy"):]),
                                    rc_id=rc_id)
            return

        if rc_id is not None:
            idx = find_rollcall_index(cid, rc_id, manager)
            if idx is None:
                await _refuse_closed_panel(call, cid)
                return
            rc_number = idx + 1
        else:
            idx = await _resolve_legacy_panel(call, cid, rc_number)
            if idx is None:
                return
            rc_number = idx + 1

        rc = manager.get_rollcalls(cid)[rc_number - 1]

        # ── IN / OUT / MAYBE ──────────────────────────────────────────────────
        if action in ("in", "out", "maybe"):
            await _cb_vote(call, cid, rc_number, rc, action)
            return

        # ── Lists submenu ─────────────────────────────────────────────────────
        if action == "lists":
            await _cb_lists_menu(call, cid, rc_number, rc)
            return

        if action in ("wi", "wo", "wm", "ww"):
            await _cb_list_view(call, cid, rc_number, rc, action)
            return

        # ── Teams sheet (handlers/teams.py) ───────────────────────────────────
        if action == "teams":
            from handlers.teams import show_teams
            await show_teams(call, cid, rc)
            return

        # ── Back to main panel ────────────────────────────────────────────────
        if action == "status":
            await _cb_status(call, cid, rc_number, rc)
            return

        # ── Refresh ───────────────────────────────────────────────────────────
        if action == "refresh":
            await _cb_refresh(call, cid, rc_number, rc)
            return

        # ── Show end confirmation ─────────────────────────────────────────────
        if action == "end":
            await _cb_end_prompt(call, cid, rc_number, rc)
            return

        # ── Confirm end rollcall ──────────────────────────────────────────────
        if action == "endconfirm":
            await _cb_end_confirm(call, cid, rc_number, rc)
            return

        # ── "Keep it open" on the /erc question ───────────────────────────────
        if action == "endkeep":
            await _cb_end_keep(call, cid, rc_number, rc)
            return

        # ── Cancel end rollcall ───────────────────────────────────────────────
        if action == "endcancel":
            await _cb_end_cancel(call, cid, rc_number, rc)
            return

        # ── Cancel rollcall (no stats) — show confirmation ──────────────────────
        if action == "cancelrc":
            await _cb_cancelrc_prompt(call, cid, rc_number, rc)
            return

        # ── Confirm cancel rollcall — ask for optional reason ───────────────────
        if action == "cancelyes":
            await _cb_cancelrc_yes(call, cid, rc_number, rc)
            return

        # ── Dismiss cancel-rollcall confirmation ────────────────────────────────
        if action == "canceldismiss":
            await _cb_cancelrc_dismiss(call, cid, rc_number, rc)
            return

        await bot.answer_callback_query(call.id, "Unknown action")

    except Exception as e:
        err_str = str(e)
        if "query is too old" in err_str or "query ID is invalid" in err_str:
            logging.warning(f"[{_ts()}] Stale callback ignored ({call.data[:50]}): {err_str[:80]}")
            return
        logging.exception("Error in callback_handler")
        try:
            await bot.answer_callback_query(call.id, "⚠️ Something went wrong.")
        except Exception:
            pass  # already logged above; nothing more useful to do if even the alert fails
