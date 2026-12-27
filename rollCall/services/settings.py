"""
Chat-level settings services — timezone, shh/louder, location,
event_fee, individual_fee, when (finalize_date), set_limit (per-rollcall).

All return a dict describing what changed.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytz

from exceptions import incorrectParameter, parameterMissing, timeError
from rollcall_manager import manager
from db import (
    get_all_chat_ids,
    get_or_create_chat,
    log_admin_action,
    update_chat_settings,
)
from .common import (record_promotion_stats, resolve_rollcall_or_raise,
                     serialize_rollcall, serialize_user)


def get_chat_settings(chat_id: int) -> dict:
    """Return current chat-level settings."""
    chat = manager.get_chat(chat_id)
    row = get_or_create_chat(chat_id)
    return {
        "chat_id": chat_id,
        "group_name": row.get("group_name"),
        "timezone": chat.get("timezone", "Asia/Kolkata"),
        "shh_mode": manager.get_shh_mode(chat_id),
        "admin_rights": manager.get_admin_rights(chat_id),
        "ghost_tracking_enabled": manager.get_ghost_tracking_enabled(chat_id),
        "absent_limit": manager.get_absent_limit(chat_id),
    }


def set_timezone(
    chat_id: int,
    timezone: str,
    admin_user_id: int,
    admin_name: str,
) -> dict:
    """
    Set the chat's timezone.
    Raises:
      incorrectParameter — unrecognised IANA timezone string.
    """
    try:
        pytz.timezone(timezone)
    except pytz.exceptions.UnknownTimeZoneError:
        raise incorrectParameter(
            f"'{timezone}' is not a valid timezone. "
            "Check https://en.wikipedia.org/wiki/List_of_tz_database_time_zones"
        )
    update_chat_settings(chat_id, timezone=timezone)
    chat = manager.get_chat(chat_id)
    chat["timezone"] = timezone
    for rc in manager.get_rollcalls(chat_id):
        rc.timezone = timezone
        rc.save()
    log_admin_action(chat_id, admin_user_id, admin_name,
                     "timezone", details=timezone)
    return {"timezone": timezone}


def set_shh_mode(
    chat_id: int,
    enabled: bool,
    admin_user_id: int,
    admin_name: str,
) -> dict:
    """Toggle silent (shh) or verbose (louder) mode. Either one ends
    bundled vote notices (services.vote_digest) — both name a mode."""
    manager.set_shh_mode(chat_id, enabled)
    from services.vote_digest import clear_bundling
    clear_bundling(chat_id)
    log_admin_action(chat_id, admin_user_id, admin_name,
                     "shh" if enabled else "louder")
    return {"shh_mode": enabled}


def set_rollcall_limit(
    chat_id: int,
    limit: int,
    admin_user_id: int,
    admin_name: str,
    rc_number: int = 0,
) -> dict:
    """
    Set the IN-list cap for one rollcall.
    Pass limit=0 to remove the cap.
    """
    # One implementation of "the cap moved". This used to just overwrite
    # inListLimit, so clearing the cap (limit=0) left everyone on the
    # waitlist stranded there — invisible on the panel (no limit → no
    # waitlist section) and liable to be promoted later after voting OUT.
    # Callers that announce should use set_wait_limit for its promoted/
    # demoted lists.
    return set_wait_limit(chat_id, limit, admin_user_id, admin_name, rc_number)["rollcall"]


def _rc_db_id(rc) -> int | None:
    return getattr(rc, "id", None) or getattr(rc, "db_id", None)


def set_wait_limit(
    chat_id: int,
    limit: int,
    admin_user_id: int,
    admin_name: str,
    rc_number: int = 0,
) -> dict:
    """
    Set the IN-list cap and rebalance the lists immediately.

    Returns a dict with:
      - rollcall: serialized rollcall after change
      - old_limit: int | None
      - new_limit: int
      - was_full: bool
      - demoted: list[dict]  — users moved IN → front of WAIT (real and proxy, serialized)
      - promoted: list[dict] — users moved WAIT → IN (serialized)
    """
    rc = resolve_rollcall_or_raise(chat_id, rc_number)

    if limit < 0:
        raise incorrectParameter("Limit must be 0 (no cap) or a positive integer.")
    with rc.all_or_nothing():
        return _apply_limit(rc, chat_id, limit, admin_user_id, admin_name, rc_number)


def _apply_limit(rc, chat_id, limit, admin_user_id, admin_name, rc_number) -> dict:
    old_limit = rc.inListLimit
    was_full = old_limit is not None and len(rc.inList) >= int(old_limit)
    demoted = []
    promoted = []

    # limit=0 means "clear the cap" — promote everyone on waitlist to IN
    if limit == 0:
        rc.inListLimit = None
        moving = list(rc.waitList)
        rc.inList.extend(moving)
        rc.waitList = []
        rc_db_id = _rc_db_id(rc)
        for u in moving:
            rc._save_user_to_db(u, "in")
            record_promotion_stats(chat_id, rc_db_id, u.user_id)
        rc.save()
        log_admin_action(chat_id, admin_user_id, admin_name, "set_limit", details="0 (cleared)")
        promoted = [serialize_user(u) for u in moving]
        return {
            "rollcall": serialize_rollcall(rc, rc_number),
            "old_limit": old_limit,
            "new_limit": None,
            "was_full": was_full,
            "demoted": demoted,
            "promoted": promoted,
        }

    rc.inListLimit = limit
    rc.save()

    log_admin_action(chat_id, admin_user_id, admin_name,
                     "set_limit", details=str(limit))

    if len(rc.inList) > limit:
        # Demoted members go to the FRONT of the waitlist, in their IN order:
        # they had a place on the list before any waiter did, so a lowered
        # cap must not queue them behind people who arrived after them.
        excess = rc.inList[limit:]
        rc.inList = rc.inList[:limit]
        rc.waitList = excess + rc.waitList
        for u in excess:
            rc._save_user_to_db(u, "waitlist")
        from db import reorder_waitlist
        reorder_waitlist(_rc_db_id(rc), [u.user_id for u in rc.waitList])
        rc.save()
        # Proxies too — a guest pushed off the list is a state change the
        # group must hear about just like a member's.
        demoted = [serialize_user(u) for u in excess]

    elif len(rc.inList) < limit:
        slots = limit - len(rc.inList)
        moving = rc.waitList[:slots]
        rc.inList.extend(moving)
        rc.waitList = rc.waitList[slots:]
        rc_db_id = _rc_db_id(rc)
        for u in moving:
            rc._save_user_to_db(u, "in")
            record_promotion_stats(chat_id, rc_db_id, u.user_id)
        rc.save()
        promoted = [serialize_user(u) for u in moving]

    return {
        "rollcall": serialize_rollcall(rc, rc_number),
        "old_limit": old_limit,
        "new_limit": limit,
        "was_full": was_full,
        "demoted": demoted,
        "promoted": promoted,
    }


def set_location(
    chat_id: int,
    location: str,
    admin_user_id: int,
    admin_name: str,
    rc_number: int = 0,
) -> dict:
    """Set the location field on a rollcall."""
    from services.common import cap_text
    cap_text(location, "location")
    rc = resolve_rollcall_or_raise(chat_id, rc_number)
    rc.location = location.strip() or None
    rc.save()
    log_admin_action(chat_id, admin_user_id, admin_name,
                     "location", details=location)
    return serialize_rollcall(rc, rc_number)


def require_readable_fee(fee: str, chat_id=None) -> int | None:
    """Validate free-text fee input; returns the amount in the group's stored
    units (None for empty = clear). Raises incorrectParameter for
    no/ambiguous/non-positive amount."""
    if not (fee or "").strip():
        return None
    import money as _money
    from services.dues import parse_fee_amount
    dec = _money.decimals(chat_id) if chat_id is not None else 0
    amount = parse_fee_amount(fee, dec)
    if amount is None or amount <= 0:
        sym = _money.symbol(chat_id) if chat_id is not None else "₹"
        how = ("whole amounts, e.g. /ef 1200, /ef 1,200 or /ef " + sym + "1,500" if dec == 0
               else f"up to {dec} decimals, e.g. /ef 120, /ef 120.50 or /ef {sym}1,200")
        raise incorrectParameter(
            f"Couldn't read a fee amount from '{fee.strip()}'. Use {how} (no shorthand like 1.2k)."
        )
    return amount


def set_event_fee(
    chat_id: int,
    fee: str,
    admin_user_id: int,
    admin_name: str,
    rc_number: int = 0,
) -> dict:
    """Set the event fee on a rollcall.

    A non-empty fee must contain an amount /settle_dues can read the same
    way (see services.dues.parse_fee_amount) — "1.2k" is refused here rather
    than settled as ₹1 later."""
    from services.common import cap_text
    cap_text(fee, "fee")
    require_readable_fee(fee, chat_id)
    rc = resolve_rollcall_or_raise(chat_id, rc_number)
    rc.event_fee = fee.strip() or None
    rc.save()
    log_admin_action(chat_id, admin_user_id, admin_name,
                     "event_fee", details=fee)
    return serialize_rollcall(rc, rc_number)


def set_rollcall_time(
    chat_id: int,
    rc_number: int,
    datetime_str: str,
    admin_user_id: int,
    admin_name: str,
) -> dict:
    """
    Set or cancel the finalize datetime for a rollcall.

    Pass datetime_str="cancel" to clear both finalizeDate and reminder.
    Otherwise pass "DD-MM-YYYY HH:MM" in the rollcall's configured timezone.

    Returns:
      {"rollcall": ..., "cancelled": bool, "reminder_reset": bool}
    Raises:
      rollCallNotStarted — no rollcall at rc_number
      incorrectParameter — bad format
      timeError          — date is in the past
    """
    rc = resolve_rollcall_or_raise(chat_id, rc_number)

    if datetime_str.strip().lower() == "cancel":
        rc.finalizeDate = None
        rc.reminder = None
        rc.save()
        log_admin_action(chat_id, admin_user_id, admin_name,
                         "set_rollcall_time", details="cancelled",
                         rollcall_id=getattr(rc, "id", None))
        return {"rollcall": serialize_rollcall(rc, rc_number), "cancelled": True, "reminder_reset": False}

    tz = pytz.timezone(rc.timezone)
    try:
        date = datetime.strptime(datetime_str.strip(), "%d-%m-%Y %H:%M")
    except ValueError:
        raise incorrectParameter(
            f"'{datetime_str}' is not a valid datetime. Use DD-MM-YYYY HH:MM (e.g. 25-12-2026 18:30)."
        )
    date = tz.localize(date)
    now = datetime.now(tz)
    if now > date:
        raise timeError("Please provide valid future datetime.")

    reminder_reset = rc.reminder is not None
    rc.finalizeDate = date
    rc.reminder = None
    rc.save()
    log_admin_action(chat_id, admin_user_id, admin_name,
                     "set_rollcall_time", details=date.strftime("%d-%m-%Y %H:%M"),
                     rollcall_id=getattr(rc, "id", None))
    # A close time only means something if the loop that enforces it runs.
    from check_reminders import ensure_reminder_loop
    ensure_reminder_loop(chat_id, rc.timezone)
    return {
        "rollcall": serialize_rollcall(rc, rc_number),
        "cancelled": False,
        "reminder_reset": reminder_reset,
        "finalize_str": date.strftime("%d-%m-%Y %H:%M"),
        "timezone": rc.timezone,
    }


def set_reminder(
    chat_id: int,
    rc_number: int,
    hours: int | None,
    admin_user_id: int,
    admin_name: str,
) -> dict:
    """
    Set or cancel the reminder for a rollcall.

    Pass hours=None to cancel. Otherwise hours must be >= 1 and the
    reminder time (finalizeDate - hours) must be in the future.

    Returns:
      {"rollcall": ..., "cancelled": bool, "hours": int|None}
    Raises:
      rollCallNotStarted — no rollcall at rc_number
      parameterMissing   — finalizeDate not set
      incorrectParameter — hours < 1 or reminder already in the past
    """
    rc = resolve_rollcall_or_raise(chat_id, rc_number)

    if hours is None:
        rc.reminder = None
        rc.save()
        log_admin_action(chat_id, admin_user_id, admin_name,
                         "set_reminder", details="cancelled",
                         rollcall_id=getattr(rc, "id", None))
        return {"rollcall": serialize_rollcall(rc, rc_number), "cancelled": True, "hours": None}

    if rc.finalizeDate is None:
        raise parameterMissing("First you need to set a finalize time for the current rollcall.")
    if hours < 1:
        raise incorrectParameter("Hours must be higher than 1.")

    tz = pytz.timezone(rc.timezone)
    finalize = rc.finalizeDate
    if finalize.tzinfo is None:
        finalize = tz.localize(finalize)
    if finalize - timedelta(hours=hours) < datetime.now(tz):
        raise incorrectParameter("Reminder notification time is less than current time, please set it correctly.")

    rc.reminder = hours
    rc.save()
    log_admin_action(chat_id, admin_user_id, admin_name,
                     "set_reminder", details=f"{hours}h",
                     rollcall_id=getattr(rc, "id", None))
    return {"rollcall": serialize_rollcall(rc, rc_number), "cancelled": False, "hours": hours}


def get_individual_fee(chat_id: int, rc_number: int = 0) -> dict:
    """
    Compute the per-person fee for a rollcall based on event_fee / IN-list size.

    Returns:
      {"event_fee": str, "in_count": int, "individual_fee": float}
    Raises:
      rollCallNotStarted — no rollcall at rc_number
      parameterMissing   — no event fee set
    """
    rc = resolve_rollcall_or_raise(chat_id, rc_number)
    if rc.event_fee is None:
        raise parameterMissing("No event fee set. Use /event_fee to set one first.")
    in_count = len(rc.inList)
    # Read like /settle_dues and the end summary read it: the first amount.
    # Joining every digit made "600 + 200" 600200 and "120.50" 12050.
    from services.dues import expected_share, parse_fee_amount
    import money as _money
    dec = _money.decimals(chat_id)
    units = parse_fee_amount(rc.event_fee, dec)
    if units is None:
        raise incorrectParameter(
            f"Couldn't read an amount from the fee '{rc.event_fee}'. Set it with /event_fee, e.g. /event_fee 1200.")
    individual = round(units / 10 ** dec / in_count, 2) if in_count > 0 else 0.0
    share = expected_share(chat_id, rc.event_fee, in_count)
    if share is not None:
        individual = share / 10 ** dec      # what a dues group is charged, rounded up
    return {
        "event_fee": str(rc.event_fee),
        "in_count": in_count,
        "individual_fee": individual,
    }


def set_admin_rights(
    chat_id: int,
    enabled: bool,
    admin_user_id: int,
    admin_name: str,
) -> dict:
    """
    Enable or disable admin-only mode for a chat.

    Returns:
      {"admin_rights": bool}
    """
    manager.set_admin_rights(chat_id, enabled)
    log_admin_action(chat_id, admin_user_id, admin_name,
                     "set_admins" if enabled else "unset_admins")
    return {"admin_rights": enabled}


def list_groups() -> list:
    """
    Return summary info for every known chat — used by the bearer-token
    admin REST API (api/routes/groups.py).

    Each entry: {chat_id, group_name, timezone, active_rollcalls, absent_limit, ghost_tracking_enabled}
    """
    chat_ids = get_all_chat_ids()
    groups = []
    for cid in chat_ids:
        row = get_or_create_chat(cid)
        active = len(manager.get_rollcalls(cid))
        groups.append({
            "chat_id": cid,
            "group_name": row.get("group_name"),
            "timezone": row.get("timezone", "Asia/Kolkata"),
            "active_rollcalls": active,
            "absent_limit": row.get("absent_limit", 1),
            "ghost_tracking_enabled": bool(row.get("ghost_tracking_enabled", True)),
            "admin_rights": bool(row.get("admin_rights", False)),
            "group_web_token": row.get("group_web_token"),
        })
    return groups


def update_group_settings(
    chat_id: int,
    admin_user_id: int,
    admin_name: str,
    timezone: str | None = None,
    shh_mode: bool | None = None,
    admin_rights: bool | None = None,
    ghost_tracking_enabled: bool | None = None,
    absent_limit: int | None = None,
) -> dict:
    """
    Batch-update one or more chat-level settings from the admin API.

    Only fields that are not None are changed.
    Returns the full settings dict after applying changes.
    """
    if timezone is not None:
        set_timezone(chat_id, timezone, admin_user_id, admin_name)
    if shh_mode is not None:
        set_shh_mode(chat_id, shh_mode, admin_user_id, admin_name)
    if admin_rights is not None:
        set_admin_rights(chat_id, admin_rights, admin_user_id, admin_name)
    if ghost_tracking_enabled is not None:
        from services.ghost import toggle_ghost_tracking
        toggle_ghost_tracking(chat_id, ghost_tracking_enabled, admin_user_id, admin_name)
    if absent_limit is not None:
        from services.ghost import set_absent_limit
        set_absent_limit(chat_id, absent_limit, admin_user_id, admin_name)
    return get_chat_settings(chat_id)
