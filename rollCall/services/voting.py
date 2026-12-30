"""
Voting services — vote_in, vote_out, vote_maybe.

Framework-agnostic. Takes primitive args, returns a structured dict
describing what happened so adapters can render or respond accordingly.

The ghost-reconfirmation prompt (the "you've ghosted N times; commit?"
flow) is INTENTIONALLY split out into a separate `check_ghost_reconfirmation_needed`
helper. Adapters call that first; if it returns `needed=True` they render
their own confirmation UX (Telegram inline buttons, REST 409 + token, etc.)
without the service ever having an opinion about UI.

`vote_in/out/maybe` all acquire `manager.get_chat_write_lock(chat_id)`
internally — same serialization the existing handlers use to prevent
vote-vs-/erc and vote-vs-vote races.
"""
from __future__ import annotations

import logging

from services import app_usage as _app_usage
from datetime import datetime

from exceptions import (
    alreadyInList,
    rollCallNotStarted,
)
from models import User
from rollcall_manager import manager
from db import (
    get_member_names,
    increment_rollcall_stat,
    increment_user_stat,
    upsert_chat_member,
)

from .common import (clean_comment, known_username, record_promotion_stats, require_own_name, resolve_rollcall_ref,
                     serialize_rollcall, serialize_user)


def _ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _rc_db_id(rc) -> int | None:
    """Mirror of bot_state.get_rc_db_id without importing bot_state (which
    would pull in telebot). Checks both .id and the legacy .db_id alias."""
    return getattr(rc, "id", None) or getattr(rc, "db_id", None)


# A member who was IN and moves OUT or MAYBE this close to game time (or
# after it) is recorded as a late drop — by then the freed slot is hard to
# fill. Recorded only, no penalty: /stats shows it so a group can see
# whether it's a few repeat cases or everyone now and then.
LATE_DROP_HOURS = 6


def _record_if_late_drop(chat_id: int, rc, user) -> None:
    """Called only for a real member who just left the IN list."""
    fin = getattr(rc, "finalizeDate", None)
    rc_db_id = _rc_db_id(rc)
    if fin is None or rc_db_id is None or not isinstance(user.user_id, int):
        return
    try:
        import pytz
        try:  # the chat's zone — what the reminder loop reads finalizeDate in
            tz = pytz.timezone(manager.get_chat(chat_id).get("timezone") or "Asia/Kolkata")
        except Exception:
            tz = pytz.timezone("Asia/Kolkata")
        if fin.tzinfo is None:
            try:
                fin = tz.localize(fin, is_dst=None)
            except Exception:
                fin = tz.localize(fin, is_dst=True)
        left = fin - datetime.now(tz)
        if left.total_seconds() > LATE_DROP_HOURS * 3600:
            return
        from db import add_late_drop
        if add_late_drop(rc_db_id, chat_id, user.user_id, user.name,
                         max(0, int(left.total_seconds() // 60))):
            logging.info(f"[{_ts()}] [RC #{rc_db_id}] late drop: user {user.user_id} "
                         f"{max(0, int(left.total_seconds() // 60))} min before game time")
    except Exception:
        # Bookkeeping only — never cost the member their vote.
        logging.exception("late-drop check failed rc=%s user=%s", rc_db_id, user.user_id)


def check_ghost_reconfirmation_needed(
    chat_id: int,
    user_id: int,
    rc_number: int = 0,
    rollcall_id: int | None = None,
) -> dict:
    """
    Check whether a real user trying to vote IN should be prompted to
    reconfirm because they've ghosted past the absent limit.

    Returns:
      {
        "needed": bool,                # True → adapter should show a confirm UI
        "ghost_count": int,            # how many sessions they've ghosted
        "absent_limit": int,           # configured limit for this chat
        "already_in": bool,            # True → skip prompt (they're already on list)
        "rollcall_title": str,         # for the prompt copy
      }

    For proxy users (string user_ids), always returns `needed=False` —
    proxies can't ghost-reconfirm themselves.

    For chats with ghost tracking disabled, always returns `needed=False`.
    """
    if not isinstance(user_id, int):
        return {"needed": False, "ghost_count": 0, "absent_limit": 0,
                "already_in": False, "rollcall_title": ""}

    if not manager.get_ghost_tracking_enabled(chat_id):
        return {"needed": False, "ghost_count": 0, "absent_limit": 0,
                "already_in": False, "rollcall_title": ""}

    _, rc = resolve_rollcall_ref(chat_id, rc_number, rollcall_id)
    from services.identity import combined_ghost_count
    ghost_count = combined_ghost_count(chat_id, user_id=user_id)
    absent_limit = manager.get_absent_limit(chat_id)
    already_in = any(u.user_id == user_id for u in rc.inList)
    needed = (ghost_count >= absent_limit) and not already_in
    return {
        "needed": needed,
        "ghost_count": ghost_count,
        "absent_limit": absent_limit,
        "already_in": already_in,
        "rollcall_title": rc.title,
    }


async def vote_in(
    chat_id: int,
    user_id: int | str,
    first_name: str,
    username: str | None = None,
    comment: str | None = None,
    rc_number: int = 0,
    rollcall_id: int | None = None,
) -> dict:
    """
    Cast an IN vote.

    Args:
      chat_id    — chat owning the rollcall
      user_id    — int for real Telegram users, str for proxies (but
                    proxy voting normally goes through services.proxy in a
                    future PR; this accepts both for symmetry today)
      first_name — display name
      username   — optional Telegram @handle
      comment    — optional vote comment
      rc_number  — 0-based index of the rollcall (default first)
      rollcall_id — db id of the rollcall. When given it wins over
                    rc_number and is resolved INSIDE the write lock, so a
                    vote that races /erc can never land in whichever rollcall
                    slid into the old position (raises rollCallClosed).

    Returns:
      {
        "action": "added" | "waitlisted",
        "rollcall": {...serialized rollcall after the vote...},
        "user": {...serialized user...},
        "rc_number_1based": int,
      }

    Raises:
      rollCallNotStarted   — no active rollcall
      incorrectParameter   — rc_number out of range
      alreadyInList        — user is already on the IN list
    """
    async with manager.get_chat_write_lock(chat_id):
        return vote_in_locked(chat_id, user_id, first_name, username, comment,
                              rc_number, rollcall_id)


def _shown_name(chat_id, user_id, first_name) -> str:
    """The name an admin gave this member (services/rename), whatever name
    the caller has for them."""
    if not isinstance(user_id, int):
        return first_name
    names = get_member_names(chat_id, user_id)
    custom = names.get("custom_name") if isinstance(names, dict) else None
    return custom or first_name


def _note_for(user, comment, lists) -> str:
    """The note to save with this vote. A typed command always sends one
    ("" clears it); a panel button tap sends none (None) — that keeps the
    note the voter already has in that list, so tapping your own status is
    "already IN", not a silent wipe of "running late" announced as a vote."""
    if comment is not None:
        return clean_comment(comment)
    for lst in lists:
        for u in lst:
            if u.user_id == user.user_id:
                return u.comment or ""
    return ""


@_app_usage.counts_vote
def vote_in_locked(chat_id, user_id, first_name, username=None, comment=None,
                   rc_number: int = 0, rollcall_id: int | None = None) -> dict:
    """vote_in's body, for a caller that ALREADY holds the chat write lock
    (asyncio locks aren't re-entrant) and must do more under the same hold —
    the web vote replacing a stale guest entry with the verified member."""
    rc_number, rc = resolve_rollcall_ref(chat_id, rc_number, rollcall_id)
    first_name = _shown_name(chat_id, user_id, first_name)
    require_own_name(chat_id, rc, user_id, first_name, username)
    username = username or known_username(chat_id, rc, user_id, first_name)
    user = User(first_name, username, user_id, rc.allNames)
    user.comment = _note_for(user, comment, (rc.inList, rc.waitList))

    if isinstance(user.user_id, int):
        upsert_chat_member(chat_id, user.user_id, first_name, username)

    result = rc.addIn(user)   # writes the vote itself; nothing else on the rollcall changed

    rc_db_id = _rc_db_id(rc)
    if result not in ("AB", "AC", "AU", "AW", "AUW") and rc_db_id is not None and isinstance(user.user_id, int):
        increment_user_stat(chat_id, user.user_id, "total_in")
        increment_rollcall_stat(rc_db_id, "total_in")

    if result == "AB":
        raise alreadyInList(f"{user.name}, you're already IN for '{rc.title}'.")
    if result == "AW":
        pos = next((i + 1 for i, u in enumerate(rc.waitList) if u.user_id == user.user_id), None)
        pos_note = f" (#{pos} in line)" if pos else ""
        raise alreadyInList(
            f"{user.name}, you're on the WAITING list for '{rc.title}'{pos_note} — "
            "you'll be moved IN automatically when a spot opens."
        )

    # AUW = comment updated while still waitlisted — must announce WAITING,
    # not IN (the member's status hasn't changed).
    action = "waitlisted" if result in ("AC", "AUW") else "added"
    return {
        "action": action,
        "rollcall": serialize_rollcall(rc, rc_number),
        "user": serialize_user(user),
        "rc_number_1based": rc_number + 1,
        # Already in this list: only the note changed (added, edited or
        # cleared). Announce it as that — not as a fresh vote.
        "note_only": isinstance(result, str) and result in ("AU", "AUW"),
    }


async def vote_out(
    chat_id: int,
    user_id: int | str,
    first_name: str,
    username: str | None = None,
    comment: str | None = None,
    rc_number: int = 0,
    rollcall_id: int | None = None,
) -> dict:
    """
    Cast an OUT vote. If the user was previously IN and a waitlist exists,
    the first waitlister gets promoted; the promoted user is included in
    the return so the adapter can announce / DM them.

    Returns:
      {
        "action": "added" | "moved",
        "was_in": bool,
        "promoted": {...serialized promoted user...} | None,
        "rollcall": {...serialized rollcall after the vote...},
        "user": {...serialized voter...},
        "rc_number_1based": int,
      }

    Raises:
      rollCallNotStarted, incorrectParameter, alreadyInList
    """
    async with manager.get_chat_write_lock(chat_id):
        return vote_out_locked(chat_id, user_id, first_name, username, comment,
                               rc_number, rollcall_id)


@_app_usage.counts_vote
def vote_out_locked(chat_id, user_id, first_name, username=None, comment=None,
                    rc_number: int = 0, rollcall_id: int | None = None) -> dict:
    """vote_out's body for a caller already holding the write lock."""
    rc_number, rc = resolve_rollcall_ref(chat_id, rc_number, rollcall_id)
    first_name = _shown_name(chat_id, user_id, first_name)
    require_own_name(chat_id, rc, user_id, first_name, username)
    username = username or known_username(chat_id, rc, user_id, first_name)
    user = User(first_name, username, user_id, rc.allNames)
    user.comment = _note_for(user, comment, (rc.outList,))

    if isinstance(user.user_id, int):
        upsert_chat_member(chat_id, user.user_id, first_name, username)

    was_in = any(u.user_id == user.user_id for u in rc.inList)
    result = rc.addOut(user)   # writes the vote itself; nothing else on the rollcall changed

    rc_db_id = _rc_db_id(rc)
    if result not in ("AB", "AU") and rc_db_id is not None and isinstance(user.user_id, int):
        increment_user_stat(chat_id, user.user_id, "total_out")
        increment_rollcall_stat(rc_db_id, "total_out")

    if result == "AB":
        raise alreadyInList(f"{user.name}, you're already OUT for '{rc.title}'.")
    if was_in:
        _record_if_late_drop(chat_id, rc, user)

    promoted = None
    action = "added"
    if isinstance(result, User):
        promoted = serialize_user(result)
        action = "moved"
        record_promotion_stats(chat_id, rc_db_id, result.user_id)
    elif was_in:
        # The voter was on IN list, now moved to OUT — still "added" semantics
        # for the caller, but flagging via was_in tells adapter to phrase it
        # as a move rather than a fresh OUT.
        action = "moved"

    return {
        "action": action,
        "was_in": was_in,
        "promoted": promoted,
        "rollcall": serialize_rollcall(rc, rc_number),
        "user": serialize_user(user),
        "rc_number_1based": rc_number + 1,
        # Already in this list: only the note changed (added, edited or
        # cleared). Announce it as that — not as a fresh vote.
        "note_only": isinstance(result, str) and result in ("AU", "AUW"),
    }


async def vote_maybe(
    chat_id: int,
    user_id: int | str,
    first_name: str,
    username: str | None = None,
    comment: str | None = None,
    rc_number: int = 0,
    rollcall_id: int | None = None,
) -> dict:
    """
    Cast a MAYBE vote. Same promotion semantics as vote_out — if the voter
    was IN and a waitlister exists, that waitlister gets promoted.

    Returns:
      {
        "action": "added" | "moved",
        "was_in": bool,
        "promoted": {...serialized promoted user...} | None,
        "rollcall": {...serialized rollcall...},
        "user": {...serialized voter...},
        "rc_number_1based": int,
      }

    Raises:
      rollCallNotStarted, incorrectParameter, alreadyInList
    """
    async with manager.get_chat_write_lock(chat_id):
        return vote_maybe_locked(chat_id, user_id, first_name, username, comment,
                                 rc_number, rollcall_id)


@_app_usage.counts_vote
def vote_maybe_locked(chat_id, user_id, first_name, username=None, comment=None,
                      rc_number: int = 0, rollcall_id: int | None = None) -> dict:
    """vote_maybe's body for a caller already holding the write lock."""
    rc_number, rc = resolve_rollcall_ref(chat_id, rc_number, rollcall_id)
    first_name = _shown_name(chat_id, user_id, first_name)
    require_own_name(chat_id, rc, user_id, first_name, username)
    username = username or known_username(chat_id, rc, user_id, first_name)
    user = User(first_name, username, user_id, rc.allNames)
    user.comment = _note_for(user, comment, (rc.maybeList,))

    if isinstance(user.user_id, int):
        upsert_chat_member(chat_id, user.user_id, first_name, username)

    was_in = any(u.user_id == user.user_id for u in rc.inList)
    result = rc.addMaybe(user)   # writes the vote itself; nothing else on the rollcall changed

    rc_db_id = _rc_db_id(rc)
    if result not in ("AB", "AU") and rc_db_id is not None and isinstance(user.user_id, int):
        increment_user_stat(chat_id, user.user_id, "total_maybe")
        increment_rollcall_stat(rc_db_id, "total_maybe")

    if result == "AB":
        raise alreadyInList(f"{user.name}, you're already MAYBE for '{rc.title}'.")
    if was_in:
        _record_if_late_drop(chat_id, rc, user)

    promoted = None
    action = "added"
    if isinstance(result, User):
        promoted = serialize_user(result)
        action = "moved"
        record_promotion_stats(chat_id, rc_db_id, result.user_id)
    elif was_in:
        action = "moved"

    return {
        "action": action,
        "was_in": was_in,
        "promoted": promoted,
        "rollcall": serialize_rollcall(rc, rc_number),
        "user": serialize_user(user),
        "rc_number_1based": rc_number + 1,
        # Already in this list: only the note changed (added, edited or
        # cleared). Announce it as that — not as a fresh vote.
        "note_only": isinstance(result, str) and result in ("AU", "AUW"),
    }
