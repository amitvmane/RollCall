"""
Rollcall lifecycle services — start, end, list, get.

These are framework-agnostic: take primitive args, call into
`rollcall_manager.manager` and `db`, return dicts. No telebot, no markdown,
no send_message.

Adapters (Telegram handlers, future REST API) are responsible for parsing
their input, calling these services, and formatting the returned dicts.
"""
from __future__ import annotations
from utils.tasks import spawn as _spawn

import asyncio
import logging
from datetime import datetime

import pytz

from exceptions import (
    amountOfRollCallsReached,
    incorrectParameter,
    insufficientPermissions,
    rollCallNotStarted,
)
from functions import get_next_weekday_datetime
from rollcall_manager import manager
from db import (
    get_or_create_chat,
    increment_user_stat,
    log_admin_action,
    update_rollcall as _db_update_rollcall,
)

from .common import (
    MAX_ROLLCALLS_PER_CHAT,
    resolve_rollcall_or_raise,
    serialize_rollcall,
)


def _ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _resolve_close_time(chat_id: int, event_day, event_time, finalize_at):
    """Work out a rollcall's closing time, or refuse to guess.

    Returns (tzname, finalize_datetime); either may be None when the caller
    asked for no closing time at all, which is a valid open-ended rollcall.

    Raises incorrectParameter when a closing time WAS supplied and could not
    be read. It used to be skipped silently, which produced a rollcall that
    opened, looked completely normal in every list and panel, and then never
    closed — no reminders, no auto-close, nothing until somebody noticed days
    later and ran /erc by hand. That is the same symptom as the 10.4
    template-offset bug, and expensive for the same reason: nothing is visible
    at the moment it happens.

    Separate from start_rollcall so it runs before the rollcall exists — see
    the call site.
    """
    # Half a weekly slot is not a weekly slot. Without this the pair just
    # failed the `and` below and the whole block was skipped, so "close it
    # every Friday" sent without a time produced exactly the silent
    # never-closing rollcall described above.
    if not finalize_at and bool(event_day) != bool(event_time):
        raise incorrectParameter(
            "A weekly closing slot needs both a day and a time — "
            f"got {'a day but no time' if event_day else 'a time but no day'}. "
            "e.g. Friday 18:30."
        )

    if not (finalize_at or (event_day and event_time)):
        return None, None

    tzname = manager.get_chat(chat_id).get("timezone", "Asia/Kolkata")
    try:
        tz = pytz.timezone(tzname)
    except Exception:
        tz = pytz.timezone("Asia/Kolkata")
        tzname = "Asia/Kolkata"

    # finalize_at wins over event_day/event_time: an exact one-off is more
    # specific than "next Xday". Documented in start_rollcall's docstring.
    if finalize_at:
        try:
            dt = datetime.fromisoformat(finalize_at.replace("Z", "+00:00"))
        except (ValueError, AttributeError, TypeError):
            raise incorrectParameter(
                f"Couldn't read '{finalize_at}' as a closing time. "
                "Expected an ISO 8601 datetime, e.g. 2026-10-01T18:30:00Z."
            )
        if dt.tzinfo is None:
            dt = pytz.utc.localize(dt)
        return tzname, dt.astimezone(tz)

    dt = get_next_weekday_datetime(tz, event_day, event_time)
    if dt is None:
        raise incorrectParameter(
            f"Couldn't read '{event_day} {event_time}' as a closing time. "
            "Expected a weekday name and a 24-hour HH:MM, e.g. Friday 18:30."
        )
    return tzname, dt


async def start_rollcall(
    chat_id: int,
    title: str | None,
    started_by_user_id: int,
    started_by_name: str,
    started_by_username: str | None = None,
    location: str | None = None,
    fee: str | None = None,
    limit: int | None = None,
    event_day: str | None = None,
    event_time: str | None = None,
    finalize_at: str | None = None,
) -> dict:
    """
    Create a new active rollcall for the chat.

    Args:
      chat_id           — Telegram chat id (or platform-equivalent later)
      title             — title for the rollcall. `None` or empty falls back to '<Empty>'.
      started_by_*      — identity of the user starting it (for audit log)
      location, fee, limit — optional, applied directly to the same rollcalls
        table columns start_template uses.
      event_day, event_time — optional weekday name + HH:MM. Only meaningful
        for a rollcall that will recur (a weekly/biweekly/monthly template) —
        "closes next occurrence of this weekday." Ignored if finalize_at is
        also given.
      finalize_at — optional UTC ISO 8601 datetime string (e.g. from a web
        <input type="datetime-local"> converted via JS toISOString()) for a
        ONE-TIME rollcall's exact close time — the same underlying
        rc.finalizeDate field services.settings.set_rollcall_time sets via
        /set_rollcall_time, just applied at creation instead of after the
        fact. Takes precedence over event_day/event_time when both are
        given (a one-off exact date is more specific than "next Xday").

    Returns:
      Dict with the created rollcall's serialized state, plus a `rc_index`
      (0-based position) so callers know which `::N` to address it as.

    Raises:
      amountOfRollCallsReached — if chat already has MAX_ROLLCALLS_PER_CHAT
                                  active rollcalls.
      incorrectParameter       — if a closing time WAS supplied (finalize_at,
                                  or event_day+event_time) but could not be
                                  parsed. Supplying none at all is valid and
                                  creates an open-ended rollcall; what is
                                  refused is asking for a close time we then
                                  silently fail to set.

    NOTE: This service does NOT enforce admin permissions. Adapters must
    check chat-admin status with platform-specific APIs before calling
    (Telegram bot does this via `admin_rights`). Centralising the
    permission check here would require platform-specific code in the
    service, defeating the abstraction.
    """
    rollcalls = manager.get_rollcalls(chat_id)
    if len(rollcalls) >= MAX_ROLLCALLS_PER_CHAT:
        raise amountOfRollCallsReached(
            f"Allowed Maximum number of active roll calls per group is {MAX_ROLLCALLS_PER_CHAT}."
        )

    # Resolve the closing time BEFORE anything is created. manager.add_rollcall
    # writes a row and appends to the chat cache, so raising after it would
    # leave a phantom rollcall behind — open-ended, visible in /rollcalls, and
    # never closing: precisely the state these checks exist to prevent.
    from services.common import cap_text, check_in_limit
    cap_text(title, "title"); cap_text(location, "location"); cap_text(fee, "fee")
    check_in_limit(limit)
    tzname, finalize_dt = _resolve_close_time(chat_id, event_day, event_time, finalize_at)

    clean_title = (title or "").strip() or "<Empty>"
    rc_index = len(rollcalls)
    rc = manager.add_rollcall(chat_id, clean_title)

    if limit is not None:
        rc.inListLimit = limit or None
    if location:
        rc.location = location
    if fee:
        rc.event_fee = fee
    if tzname:
        rc.timezone = tzname
    if finalize_dt:
        rc.finalizeDate = finalize_dt

    rc.save()

    logging.info(
        f"[{_ts()}] [CHAT {chat_id}] Rollcall started: '{clean_title}' "
        f"(RC #{rc_index + 1}) by {started_by_name} "
        f"(@{started_by_username or 'none'})"
    )
    log_admin_action(
        chat_id, started_by_user_id, started_by_name,
        "new_rollcall", target_name=clean_title,
    )

    # Auto-close / reminders / after-open DMs. Here rather than at each
    # adapter: the web and REST start paths never kicked the loop, so a
    # rollcall started there with a close time sat open until a restart.
    from check_reminders import ensure_reminder_loop
    ensure_reminder_loop(chat_id, tzname)

    announce_opened(chat_id, clean_title)

    return serialize_rollcall(rc, rc_index)


def announce_opened(chat_id: int, title: str) -> None:
    """Web push + email that a rollcall opened — background, best-effort.
    The one call for every way a rollcall starts (here and
    services.templates.build_rollcall_from_template)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return   # no event loop (a sync script): nothing to notify from
    _spawn(_push_rollcall_started(chat_id, title))


async def _push_rollcall_started(chat_id: int, title: str) -> None:
    """Background task: send web push to group subscribers when a rollcall opens."""
    try:
        from services import push as push_svc
        group_token, url = push_svc.group_link(chat_id)
        if group_token:
            await push_svc.notify_rollcall_started(group_token, title, url)
        # Email-only members without push hear about it by email.
        from services import email_notify
        email_notify.queue_rollcall_opened(chat_id, title)
    except Exception:
        logging.exception("[push] _push_rollcall_started failed chat=%s", chat_id)


async def _push_rollcall_ended(chat_id: int, title: str) -> None:
    """Background task: send web push when a rollcall closes."""
    try:
        from services import push as push_svc
        group_token, url = push_svc.group_link(chat_id)
        if group_token:
            await push_svc.notify_rollcall_ended(group_token, title, url)
    except Exception:
        logging.exception("[push] _push_rollcall_ended failed chat=%s", chat_id)


def end_question(rc, now: datetime | None = None) -> dict | None:
    """Should a person ending this rollcall first be asked "did the game
    happen?" — Played (end with stats) / Cancelled (/xrc) / Keep it open.

    Ending records attendance, streaks and a no-show review; a game called
    off for rain ended with /erc counted as played. So: ask whenever the game
    may not have happened yet — its set time is still ahead, or it has no
    time at all (nothing tells early from on time). Once the set time has
    passed, end straight away. Returns None (no question) or
    {"set_for": aware datetime | None, "label": "Sun 7:00 PM" | None,
     "away": "3h 10m" | None}. One rule for Telegram (/erc, the panel's End)
    and the web page (which applies the same test to finalize_epoch).
    """
    fd = getattr(rc, "finalizeDate", None)
    if fd is None:
        return {"set_for": None, "label": None, "away": None}
    try:
        tz = pytz.timezone(getattr(rc, "timezone", None) or "Asia/Kolkata")
    except Exception:
        tz = pytz.timezone("Asia/Kolkata")
    if fd.tzinfo is None:
        try:
            fd = tz.localize(fd)
        except Exception:
            fd = tz.localize(fd, is_dst=True)
    now = now or datetime.now(pytz.utc)
    if now >= fd:
        return None
    local = fd.astimezone(tz)
    label = local.strftime("%a %d %b, %I:%M %p").replace(" 0", " ")
    mins = int(round((fd - now).total_seconds() / 60))
    if mins >= 48 * 60:
        away = f"{mins // (24 * 60)} days"
    elif mins >= 60:
        away = f"{mins // 60}h {mins % 60}m" if mins % 60 else f"{mins // 60}h"
    else:
        away = f"{max(mins, 1)} min"
    return {"set_for": fd, "label": label, "away": away}


def end_question_text(rc) -> str | None:
    """The question's wording, or None when no question is due."""
    q = end_question(rc)
    if q is None:
        return None
    name = f"'{rc.title}'" if rc.title and rc.title != "<Empty>" else "This rollcall"
    if q["label"]:
        head = f"⏳ {name} is set for {q['label']} — {q['away']} from now."
    else:
        head = f"⏳ {name} has no game time set."
    return (f"{head}\nDid the game happen?\n\n"
            "✅ Played — end it and count attendance\n"
            "🚫 Cancelled — no stats, nobody marked absent\n"
            "↩️ Keep it open")


async def end_rollcall(
    chat_id: int,
    rc_number: int,
    ended_by_user_id: int,
    ended_by_name: str,
    ended_by_username: str | None = None,
) -> dict:
    """
    End the rollcall at the given 0-based position. Performs all DB-level
    finalization (streak updates, per-user stat increments, removal from
    the manager, panel-id renumber).

    Args:
      chat_id           — chat owning the rollcall
      rc_number         — 0-based index. 0 = first active rollcall.
      ended_by_*        — identity of user ending it

    Returns:
      {
        "ended": {...serialized snapshot of the ended rollcall...},
        "rc_number_ended_1based": int,
        "ghost_eligible": bool,           # True if ghost-mark prompt should be shown
        "ghost_rc_db_id": int | None,     # DB id of the ended rollcall for ghost callbacks
        "ended_by": {"id": ..., "name": ..., "username": ...},
        "remaining": [...serialized rollcalls left active after this one ended...],
        "renumbered": [{"old": 2, "new": 1, "title": "..."}, ...],
      }

    Raises:
      rollCallNotStarted   — no active rollcall in this chat
      incorrectParameter   — rc_number is out of range

    Caller should hold `manager.get_chat_write_lock(chat_id)` if it needs the
    end-vs-vote race exclusion that the bot's `/erc` handler uses today.
    This service intentionally does NOT acquire the chat write lock itself —
    adapters that want serialization must hold it; adapters that don't
    care (e.g. tests) can call directly.
    """
    rc = resolve_rollcall_or_raise(chat_id, rc_number)

    rc_db_id = getattr(rc, "id", None)
    ghost_tracking_on = manager.get_ghost_tracking_enabled(chat_id)
    in_users = rc.inList
    has_any_users = len(in_users) > 0

    # Sessions-voted counter. Streaks are NOT kept here any more: they are
    # computed from game history (db.get_streaks_for), so a skipped game,
    # a cancelled one, a later no-show mark or a merge can't leave them wrong.
    participants = {
        u.user_id for u in (rc.inList + rc.outList + rc.maybeList + rc.waitList)
        if isinstance(u.user_id, int)
    }
    for uid in participants:
        increment_user_stat(chat_id, uid, "total_rollcalls")

    # Snapshot before removal so caller can render finish lists / ghost UI.
    ended_snapshot = serialize_rollcall(rc, rc_number)
    ended_number_1based = rc_number + 1
    title = rc.title
    in_members_snapshot = [
        (u.user_id if isinstance(u.user_id, int) else None, u.name)
        for u in in_users
    ]

    manager.remove_rollcall(chat_id, rc_number)

    # Achievement badges — after remove_rollcall so the DB end is committed
    # and attendance counts include this game. Best-effort.
    badges = []
    try:
        from services.badges import collect_badges
        badges = collect_badges(chat_id, in_members_snapshot)
    except Exception:
        logging.exception("badge collection failed")

    logging.info(
        f"[{_ts()}] [CHAT {chat_id}] Rollcall ended: '{title}' "
        f"by {ended_by_name} (@{ended_by_username or 'none'})"
    )
    log_admin_action(
        chat_id, ended_by_user_id, ended_by_name,
        "end_rollcall", target_name=title,
    )

    # Fire web-push to subscribers — non-blocking, best-effort
    _spawn(_push_rollcall_ended(chat_id, title))

    # Renumber map: after removing rollcall #N, every later rollcall shifts
    # down by 1. Adapters use this to update panel msg ids and announce
    # the new IDs to the chat.
    remaining = manager.get_rollcalls(chat_id)
    renumbered = []
    for idx, rollcall in enumerate(remaining):
        new_id = idx + 1
        old_id = new_id if new_id < ended_number_1based else new_id + 1
        if old_id != new_id:
            renumbered.append({"old": old_id, "new": new_id, "title": rollcall.title})

    # The ghost prompt should fire only if ghost tracking is on, the
    # rollcall had real participation, and it hasn't already been marked
    # absent (e.g. via a previous prompt that was answered).
    ghost_eligible = bool(
        ghost_tracking_on
        and has_any_users
        and rc_db_id
        and not getattr(rc, "absent_marked", False)
    )

    return {
        "ended": ended_snapshot,
        "rc_number_ended_1based": ended_number_1based,
        "ghost_eligible": ghost_eligible,
        "ghost_rc_db_id": rc_db_id if ghost_eligible else None,
        "rc_db_id": rc_db_id,
        "ended_by": {
            "id": ended_by_user_id,
            "name": ended_by_name,
            "username": ended_by_username,
        },
        "remaining": [serialize_rollcall(r, i) for i, r in enumerate(remaining)],
        "renumbered": renumbered,
        "badges": badges,
    }


async def cancel_rollcall(
    chat_id: int,
    rc_number: int,
    cancelled_by_user_id: int,
    cancelled_by_name: str,
    cancelled_by_username: str | None = None,
    reason: str | None = None,
) -> dict:
    """
    Cancel the rollcall at the given 0-based position without recording any stats.

    Unlike end_rollcall, this does NOT increment stat counters or offer ghost
    marking. The rollcall is persisted in history as cancelled
    (is_cancelled=True) so it is excluded from attendance rate, streak, and
    session count calculations in the portal and stats views.

    Args:
      chat_id           — chat owning the rollcall
      rc_number         — 0-based index (0 = first active rollcall)
      cancelled_by_*    — identity of admin who cancelled it
      reason            — optional free-text reason (e.g. "rain", "low count")

    Returns:
      {
        "cancelled": {...serialized snapshot of the cancelled rollcall...},
        "rc_number_ended_1based": int,
        "remaining": [...active rollcalls still open...],
        "renumbered": [{"old": 2, "new": 1, "title": "..."}, ...],
      }

    Raises:
      rollCallNotStarted  — no active rollcall in this chat
      incorrectParameter  — rc_number is out of range

    Caller should hold manager.get_chat_write_lock(chat_id) for the same race-exclusion
    reasons as end_rollcall.
    """
    rc = resolve_rollcall_or_raise(chat_id, rc_number)

    rc_db_id = getattr(rc, "db_id", None) or getattr(rc, "id", None)
    cancelled_snapshot = serialize_rollcall(rc, rc_number)
    ended_number_1based = rc_number + 1
    title = rc.title

    # Flag as cancelled in DB before manager removes it.
    # manager.remove_rollcall calls db.end_rollcall which sets is_active=False,
    # ended_at=NOW — those are additive and don't touch is_cancelled.
    if rc_db_id:
        _db_update_rollcall(rc_db_id, is_cancelled=True)

    manager.remove_rollcall(chat_id, rc_number)

    log_extra = f" (reason: {reason})" if reason else ""
    logging.info(
        f"[{_ts()}] [CHAT {chat_id}] Rollcall CANCELLED: '{title}' "
        f"by {cancelled_by_name} (@{cancelled_by_username or 'none'}){log_extra}"
    )
    log_admin_action(
        chat_id, cancelled_by_user_id, cancelled_by_name,
        "cancel_rollcall", target_name=title,
    )

    remaining = manager.get_rollcalls(chat_id)
    renumbered = []
    for idx, rollcall in enumerate(remaining):
        new_id = idx + 1
        old_id = new_id if new_id < ended_number_1based else new_id + 1
        if old_id != new_id:
            renumbered.append({"old": old_id, "new": new_id, "title": rollcall.title})

    return {
        "cancelled": cancelled_snapshot,
        "rc_number_ended_1based": ended_number_1based,
        "remaining": [serialize_rollcall(r, i) for i, r in enumerate(remaining)],
        "renumbered": renumbered,
    }


def list_rollcalls(chat_id: int) -> list[dict]:
    """
    List all active rollcalls for a chat.

    Returns a list of serialized rollcall dicts in display order
    (rc_index 0..N-1, displayed as #1..#N).
    """
    rollcalls = manager.get_rollcalls(chat_id)
    return [serialize_rollcall(rc, i) for i, rc in enumerate(rollcalls)]


def get_rollcall(chat_id: int, rc_number: int = 0) -> dict:
    """
    Get a single rollcall by 0-based index. Default is the first.

    Raises:
      rollCallNotStarted — no rollcalls active
      incorrectParameter — rc_number out of range
    """
    rc = resolve_rollcall_or_raise(chat_id, rc_number)
    return serialize_rollcall(rc, rc_number)


def set_title(
    chat_id: int,
    rc_number: int,
    title: str,
    admin_user_id: int,
    admin_name: str,
) -> dict:
    """
    Rename a rollcall. Empty title falls back to '<Empty>'.

    Returns:
      Serialized rollcall dict with the new title.
    Raises:
      rollCallNotStarted — no rollcalls active
      incorrectParameter — rc_number out of range
    """
    from services.common import cap_text
    cap_text(title, "title")
    rc = resolve_rollcall_or_raise(chat_id, rc_number)
    clean_title = title.strip() or "<Empty>"
    rc.title = clean_title
    rc.save()
    log_admin_action(
        chat_id, admin_user_id, admin_name,
        "set_title", target_name=clean_title,
        rollcall_id=getattr(rc, "id", None), details=str(rc_number + 1),
    )
    logging.info(f"[{_ts()}] [CHAT {chat_id}] Title set to '{clean_title}' by {admin_name}")
    return serialize_rollcall(rc, rc_number)
