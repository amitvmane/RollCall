"""
Admin services — delete_user_from_rollcall, set_user_status.

These are platform-agnostic: they take primitive arguments and return
plain dicts. Telegram-specific flows (confirmation buttons, _pending_deletes
state) live in the handlers; web / REST clients call these services directly
without a confirmation step (the web UI provides its own confirmation dialog).
"""

import logging
from datetime import datetime

import db
from exceptions import (incorrectParameter, insufficientPermissions,
                        parameterMissing, rollCallNotStarted)
from rollcall_manager import manager
from db import log_admin_action, delete_user_by_id, get_admin_audit_log, count_admin_audit_log

from .common import (fill_waitlist_slots, resolve_rollcall_ref,
                     serialize_rollcall, serialize_user)


def _ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_audit_log(chat_id: int, page: int = 1, per_page: int = 15) -> dict:
    """
    Return a page of admin audit log entries for a chat.

    Returns:
      {"total": int, "page": int, "total_pages": int, "per_page": int, "records": list}
    """
    total = count_admin_audit_log(chat_id)
    if total == 0:
        return {"total": 0, "page": 1, "total_pages": 1, "per_page": per_page, "records": []}
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    offset = (page - 1) * per_page
    records = get_admin_audit_log(chat_id, limit=per_page, offset=offset)
    return {
        "total": total,
        "page": page,
        "total_pages": total_pages,
        "per_page": per_page,
        "records": list(records),
    }


def _find_by_user_id(rc, user_id) -> list:
    """[(user, status)] for the member with exactly this id — an int for a
    Telegram member, the proxy's name for a proxy. Exact, so two members who
    share a first name (or a display label like "Ravi (@ravi)") can each be
    addressed on their own."""
    found = []
    for lst, status_name in ((rc.inList, "in"), (rc.outList, "out"),
                             (rc.maybeList, "maybe"), (rc.waitList, "waitlist")):
        for u in lst:
            if u.user_id == user_id and isinstance(u.user_id, type(user_id)):
                found.append((u, status_name))
    if not found and isinstance(user_id, str):      # a guest: capitals never make a different one
        listed = _guest_spelling(rc, user_id)
        if listed != user_id:
            return _find_by_user_id(rc, listed)
    return found


def _guest_spelling(rc, name: str) -> str:
    """"/delete_user mohan" removes the guest listed as "Mohan": capitals
    never make a different guest. An exact name (guest or member) is used as
    typed; otherwise the one guest whose name matches in any capitals."""
    people = rc.allNames + rc.inList + rc.outList + rc.maybeList + rc.waitList
    if any(u.user_id == name or u.name == name or getattr(u, "username", None) == name.lstrip("@")
           for u in people):
        return name
    hits = {u.user_id for u in people
            if isinstance(u.user_id, str) and u.user_id.casefold() == name.casefold()}
    return hits.pop() if len(hits) == 1 else name


def delete_user_from_rollcall(
    chat_id: int,
    rc_number: int,
    name: str,
    admin_user_id: int,
    admin_name: str,
    rollcall_id: int | None = None,
    user_id=None,
) -> dict:
    """
    Remove a user (real or proxy) from any list in the specified rollcall.

    Args:
      chat_id      — chat owning the rollcall
      rc_number    — 0-based rollcall index
      name         — display name or @username of the user to remove
      admin_user_* — identity of the admin performing the action
      rollcall_id  — db id of the rollcall; wins over rc_number (see
                     services.common.resolve_rollcall_by_id_or_raise)
      user_id      — exact member id (int) or proxy name (str); wins over
                     `name`, which can't tell namesakes apart

    Returns:
      {"deleted": name, "rc_number_1based": int, "promoted": [...],
       "rollcall": {...serialized rollcall...}}

    `promoted` lists anyone pulled waitlist→IN by the slot the deletion
    freed; adapters announce them the same way a /out promotion is
    announced. Empty when the rollcall has no limit or no waitlist.

    Raises:
      rollCallNotStarted — no active rollcall (rollCallClosed if it closed)
      incorrectParameter — rc_number out of range or user not found
      parameterMissing   — name is empty
    """
    if user_id is None and (not name or not name.strip()):
        raise parameterMissing("User name is required.")
    rc_number, rc = resolve_rollcall_ref(chat_id, rc_number, rollcall_id)
    if user_id is not None:
        found = _find_by_user_id(rc, user_id)
        if not found:
            raise incorrectParameter(
                f"User '{name or user_id}' not found in rollcall #{rc_number + 1}."
            )
        target = found[0][0]
        name = target.name
        if isinstance(target.user_id, int):
            rc_id = getattr(rc, "db_id", None) or getattr(rc, "id", None)
            if not delete_user_by_id(rc_id, target.user_id):
                raise incorrectParameter(f"User '{name}' not found in rollcall #{rc_number + 1}.")
            rc._load_users_from_db()
        elif not rc.delete_user(target.user_id):
            raise incorrectParameter(f"User '{name}' not found in rollcall #{rc_number + 1}.")
    elif not rc.delete_user(_guest_spelling(rc, name.strip())):
        raise incorrectParameter(f"User '{name}' not found in rollcall #{rc_number + 1}.")
    promoted = fill_waitlist_slots(rc)
    rc.save()
    logging.info(f"[{_ts()}] [CHAT {chat_id}] delete_user: '{name}' from RC #{rc_number + 1} by {admin_name}")
    log_admin_action(
        chat_id, admin_user_id, admin_name,
        "delete_user", target_name=name,
        rollcall_id=getattr(rc, "db_id", None) or getattr(rc, "id", None),
        details=rc.title,
    )
    return {
        "deleted": name,
        "rc_number_1based": rc_number + 1,
        "promoted": promoted,
        "rollcall": serialize_rollcall(rc, rc_number),
    }


def set_user_status(
    chat_id: int,
    rc_number: int,
    name: str,
    new_status: str,
    admin_user_id: int,
    admin_name: str,
    rollcall_id: int | None = None,
    user_id=None,
) -> dict:
    """
    Move a user to a different status list within a rollcall.

    Finds the user by display-name or @username across all lists, removes
    them from their current list, and adds them to the target list.

    Args:
      chat_id      — chat owning the rollcall
      rc_number    — 0-based rollcall index
      name         — display name or @username to match
      new_status   — "in", "out", or "maybe"
      admin_user_* — identity of the admin performing the action
      rollcall_id  — db id of the rollcall; wins over rc_number
      user_id      — exact member id (int) or proxy name (str); wins over name

    Moving someone to IN when the IN list is already at its limit is
    REFUSED (incorrectParameter) rather than performed. The alternatives were
    both worse: the old code reported "moved to IN" while actually appending
    the member to the END of the waitlist (silently costing a waitlister
    their place in line), and jumping them straight into IN over the cap
    would break the limit the admin set. Refusing changes nothing and says
    what to do instead.

    Returns:
      {"moved": name, "from_status": str, "to_status": str, "rc_number_1based": int,
       "promoted": [...], "rollcall": {...serialized rollcall...}}

    `promoted` lists anyone pulled waitlist→IN by the slot this move freed,
    so adapters can announce it rather than letting it happen silently.

    Raises:
      rollCallNotStarted — no active rollcall
      incorrectParameter — rc_number out of range / user not found / bad status / same status
      parameterMissing   — name or new_status is empty
    """
    if user_id is None and (not name or not name.strip()):
        raise parameterMissing("User name is required.")
    if new_status not in ("in", "out", "maybe"):
        raise incorrectParameter("Status must be one of: in, out, maybe")

    rc_number, rc = resolve_rollcall_ref(chat_id, rc_number, rollcall_id)

    if user_id is not None:
        candidates = _find_by_user_id(rc, user_id)
        name = name or str(user_id)
    else:
        bucket_map = (
            (rc.inList, "in"),
            (rc.outList, "out"),
            (rc.maybeList, "maybe"),
            (rc.waitList, "waitlist"),
        )
        wanted = name.lstrip("@").lower()
        candidates = []
        for lst, status_name in bucket_map:
            for u in lst:
                if (u.username and u.username.lower() == wanted) or u.name.lower() == name.lower():
                    candidates.append((u, status_name))

    if not candidates:
        raise incorrectParameter(f"User '{name}' not found in rollcall #{rc_number + 1}.")
    if len(candidates) > 1:
        distinct = {(u.user_id, s) for u, s in candidates}
        if len(distinct) > 1:
            hint = ", ".join(sorted({u.name for u, _ in candidates}))
            raise incorrectParameter(
                f"'{name}' matches multiple users ({hint}). Use the exact @username."
            )
    found_user, current_status = candidates[0]

    if current_status == new_status:
        raise incorrectParameter(
            f"User '{found_user.name}' is already {new_status.upper()} in rollcall #{rc_number + 1}."
        )

    if (new_status == "in" and rc.inListLimit is not None
            and len(rc.inList) >= int(rc.inListLimit)):
        where = "on the waitlist" if current_status == "waitlist" else current_status.upper()
        raise incorrectParameter(
            f"IN is full for '{rc.title}' ({len(rc.inList)}/{rc.inListLimit}), so "
            f"{found_user.name} stays {where}. Raise the limit or move someone "
            "out first."
        )

    # A proxy's owner lives in rc.proxy_owners, which the reload below
    # rebuilds from the db AFTER the row is gone — so the re-add would write
    # proxy_owner_id NULL and the owner would stop hearing about their proxy.
    proxy_owner = rc.get_proxy_owner(found_user.user_id) if isinstance(found_user.user_id, str) else None

    # Remove from current list, then add to new list.
    rc_db_id = getattr(rc, "db_id", None) or getattr(rc, "id", None)
    if rc_db_id is not None:
        delete_user_by_id(rc_db_id, found_user.user_id)
    rc._load_users_from_db()
    if proxy_owner is not None:
        rc.set_proxy_owner(found_user.user_id, proxy_owner)

    promoted = []
    try:
        if new_status == "in":
            rc.addIn(found_user)
        elif new_status == "out":
            moved_up = rc.addOut(found_user)
        else:
            moved_up = rc.addMaybe(found_user)
        # addOut/addMaybe return the promoted User, or an 'AB'/'AU' status
        # string on the no-op paths — only a User means a real promotion.
        if new_status != "in" and moved_up is not None and not isinstance(moved_up, str):
            promoted = [serialize_user(moved_up)]
        rc.save()
    except Exception as move_err:
        # Restore the user at their original status to prevent silent data loss.
        try:
            rc._save_user_to_db(found_user, current_status)
            rc._load_users_from_db()
        except Exception:
            logging.exception(
                "set_user_status: failed to restore '%s' after move failure — "
                "user may be missing from rollcall #%d",
                found_user.name, rc_number + 1,
            )
        raise move_err

    logging.info(
        f"[{_ts()}] [CHAT {chat_id}] set_status: '{found_user.name}' "
        f"{current_status} → {new_status} in RC #{rc_number + 1} by {admin_name}"
    )
    log_admin_action(
        chat_id, admin_user_id, admin_name,
        "set_status", target_name=f"{found_user.name} → {new_status}",
        rollcall_id=rc_db_id, details=rc.title,
    )
    return {
        "moved": found_user.name,
        "from_status": current_status,
        "to_status": new_status,
        "rc_number_1based": rc_number + 1,
        "promoted": promoted,
        "rollcall": serialize_rollcall(rc, rc_number),
    }


# ── Web-admin roles (owner / admin) ──────────────────────────────────────────
# Groundwork for running a group without asking Telegram who its admins are.
# Today every grant is equal and `web_admins` does double duty: a CACHE of a
# Telegram fact in locked-down groups, the SOURCE OF TRUTH in open ones. An
# owner concept is what lets the second case stand on its own — and it has to
# exist before a group can be switched, not after, or there is nobody with
# standing to grant anything.
#
# admin_source defaults to 'platform' (today's behaviour). 'local' is read by
# api/web_admin.check_web_admin_live, and web-only groups (identity_space) are
# always local.

VALID_ADMIN_SOURCES = ("platform", "local")


def get_admin_source(chat_id: int) -> str:
    """'platform' (ask Telegram) or 'local' (this app's own list)."""
    row = db.get_or_create_chat(chat_id) or {}
    return row.get("admin_source") or "platform"


def list_admins(chat_id: int) -> list:
    """Every grant in the chat, owners first."""
    return db.list_web_admins(chat_id)


def _require_owner(chat_id: int, actor_user_id: int) -> None:
    if db.get_web_admin_role(chat_id, actor_user_id) != "owner":
        raise insufficientPermissions(
            "Only a group owner can change who administers this group."
        )


def promote_to_owner(chat_id: int, target_user_id: int, *,
                     actor_user_id: int, actor_name: str) -> dict:
    """Make an existing admin an owner. Owners only."""
    _require_owner(chat_id, actor_user_id)
    if db.get_web_admin_role(chat_id, target_user_id) is None:
        raise incorrectParameter("That person isn't an admin of this group.")
    db.set_web_admin_role(chat_id, target_user_id, "owner")
    log_admin_action(chat_id, actor_user_id, actor_name, "promote_owner",
                     target_name=str(target_user_id))
    return {"user_id": target_user_id, "role": "owner"}


def demote_to_admin(chat_id: int, target_user_id: int, *,
                    actor_user_id: int, actor_name: str) -> dict:
    """Step an owner back down to admin.

    Refuses to remove the last owner — a group with none is one nobody can
    ever administer again, and there is no recovery path short of editing the
    database by hand.
    """
    _require_owner(chat_id, actor_user_id)
    if db.get_web_admin_role(chat_id, target_user_id) != "owner":
        raise incorrectParameter("That person isn't an owner of this group.")
    if db.count_web_admin_owners(chat_id) <= 1:
        raise insufficientPermissions(
            "This is the group's only owner — promote someone else first, "
            "otherwise nobody would be able to manage the group."
        )
    db.set_web_admin_role(chat_id, target_user_id, "admin")
    log_admin_action(chat_id, actor_user_id, actor_name, "demote_owner",
                     target_name=str(target_user_id))
    return {"user_id": target_user_id, "role": "admin"}


def revoke_admin(chat_id: int, target_user_id: int) -> bool:
    """Drop a grant entirely. Returns whether anything was removed.

    Called when a live Telegram re-check finds someone is no longer an admin,
    so it is not an operator action and takes no actor — but it still has to
    respect the one rule the whole module exists for: **never leave a chat
    without an owner.** `demote_to_admin` refuses that; deleting the row is
    the same outcome by a different route, and went straight to the database
    without consulting it.

    A chat whose only owner loses Telegram admin therefore KEEPS the grant.
    That is the deliberate choice between two imperfect states: a stale grant
    can be corrected by anyone with standing, an ownerless chat cannot be
    corrected by anyone at all. Harmless while admin_source is 'platform'
    everywhere — Telegram is still consulted, so the stale row grants nothing
    on its own — and it is the difference between a working group and an
    unrecoverable one the day a chat switches to 'local'.
    """
    if db.get_web_admin_role(chat_id, target_user_id) == "owner" \
            and db.count_web_admin_owners(chat_id) <= 1:
        logging.warning(
            "[admin] refusing to revoke chat=%s user=%s — last owner; "
            "keeping a stale grant rather than leaving the chat ownerless",
            chat_id, target_user_id,
        )
        return False
    db.revoke_web_admin(chat_id, target_user_id)
    return True


def set_admin_source(chat_id: int, source: str, *,
                     actor_user_id: int, actor_name: str) -> dict:
    """Switch a chat between asking Telegram and using its own admin list.

    Owners only, and refuses to switch to 'local' without one — a chat with no
    owner that stops asking Telegram has locked everybody out.
    """
    if source not in VALID_ADMIN_SOURCES:
        raise incorrectParameter(
            f"Unknown admin source '{source}'. Use: " + ", ".join(VALID_ADMIN_SOURCES)
        )
    _require_owner(chat_id, actor_user_id)
    from identity_space import is_local_chat
    if source == "platform" and is_local_chat(chat_id):
        raise incorrectParameter(
            "This group isn't on Telegram, so there's no Telegram admin list to use.")
    if source == "local" and db.count_web_admin_owners(chat_id) < 1:
        raise insufficientPermissions(
            "This group has no owner yet, so switching off Telegram admin "
            "checks would lock everyone out."
        )
    db.update_chat_settings(chat_id, admin_source=source)
    log_admin_action(chat_id, actor_user_id, actor_name, "set_admin_source",
                     target_name=source)
    return {"chat_id": chat_id, "admin_source": source}
