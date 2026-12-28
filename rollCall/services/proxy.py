"""
Proxy voting services — admin votes on behalf of a non-Telegram member.

Mirrors the voting service shape: primitives in, dicts out, same curated
exceptions, internally serializes via `manager.get_chat_write_lock`.

A proxy user has a string `user_id` (the proxy's name), distinguishing
them from real Telegram users whose `user_id` is an int. All waitlist /
promotion semantics are identical to real voting.
"""
from __future__ import annotations

import logging
import re

from services import app_usage as _app_usage
from datetime import datetime

from exceptions import (
    duplicateProxy,
    guestNameNeeded,
    parameterMissing,
    repeatlyName,
    rollCallNotStarted,
)
from models import User
from rollcall_manager import manager
import db
from db import (
    log_admin_action,
)

from .common import (clean_comment, record_promotion_stats, resolve_rollcall_ref,
                     serialize_rollcall, serialize_user)


_MAX_PROXY_NAME_LEN = 40


def _ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _rc_db_id(rc) -> int | None:
    return getattr(rc, "id", None) or getattr(rc, "db_id", None)


def _validate_proxy_name(name: str) -> str:
    # One space between words: "Mohan  K" and "Mohan K" are one guest.
    name = " ".join((name or "").split())
    if name.startswith("@"):
        # A guest's name is shown in group messages, where "@x" becomes a
        # mention that pings x on every update. Known members never get
        # here (_member_for_handle); anyone else is a guest called "x".
        name = name.lstrip("@").strip()
    if not name:
        raise parameterMissing("Proxy name is required")
    if len(name) > _MAX_PROXY_NAME_LEN:
        raise parameterMissing(
            f"Proxy name is too long (max {_MAX_PROXY_NAME_LEN} characters). "
            f"Got {len(name)}."
        )
    return name


def _known_spelling(chat_id: int, rc, name: str) -> str:
    """The spelling this group already uses for a typed guest name.

    Capitals never make a different guest: "/sif mohan" when "Mohan" is on
    the list is Mohan (not a second entry), and when "Mohan" played before it
    is filed under "Mohan" — one spelling, so every count, list, no-show and
    tag post keeps them together. Order: a guest on this rollcall's lists;
    else the name exactly as typed if the group has used it; else the
    group's most used spelling (latest on a tie); else as typed. Members are
    never matched by name (two people can share one) — only by @username."""
    want = name.casefold()
    for u in rc.allNames + rc.inList + rc.outList + rc.maybeList + rc.waitList:
        if isinstance(u.user_id, str) and u.user_id.casefold() == want:
            return u.user_id
    try:
        activity = db.get_proxy_name_activity(chat_id) or {}
    except Exception:
        logging.exception("guest spelling lookup failed")
        return name
    link = db.get_identity_link(chat_id, name)
    from services.rename import is_stand_in
    if (isinstance(link, dict) and link.get("renamed") and link.get("canonical_proxy_name")
            and not is_stand_in(name)):          # today's "+1" isn't the one named before
        new = link["canonical_proxy_name"]      # renamed (services/rename): the old name is them
        return next((u.user_id for u in rc.allNames
                     if isinstance(u.user_id, str) and u.user_id.casefold() == new.casefold()), new)
    if name in activity:
        return name
    variants = [(v.get("count") or 0, str(v.get("last_seen") or ""), n)
                for n, v in activity.items() if n.casefold() == want]
    return max(variants)[2] if variants else name


def guest_spelling(chat_id: int, rc, name: str) -> str:
    """A typed guest name as it will be recorded on this rollcall: cleaned
    (_validate_proxy_name) and in the group's spelling (_known_spelling).
    For callers that need the name before voting (the web guest vote)."""
    return _known_spelling(chat_id, rc, _validate_proxy_name(name))


def _member_for_handle(chat_id: int, name: str):
    """'/sif @ravi' where @ravi is a current member of this group → that
    member {user_id, first_name, username}, else None.

    Such an entry is recorded as the MEMBER's own vote, under their name:
    stored as the text "@ravi", every announcement and panel redraw printed
    "@ravi" and Telegram turned it into a mention — a ping each time. As the
    member, they also can't end up listed twice once they vote themselves.
    An @name the bot doesn't know stays a guest, without the "@" (see
    _validate_proxy_name)."""
    if not name.startswith("@") or len(name) < 2:
        return None
    wanted = name[1:].strip().lower()
    hits = [m for m in (db.get_active_members(chat_id) or [])
            if (m.get("username") or "").strip().lstrip("@").lower() == wanted
            and isinstance(m.get("user_id"), int) and not isinstance(m.get("user_id"), bool)
            and m["user_id"] > 0]
    if wanted.isdigit():        # picked from Telegram's @ list, no username (handlers/proxy)
        hits = [m for m in (db.get_active_members(chat_id) or []) if str(m.get("user_id")) == wanted]
    if len(hits) != 1:
        return None
    m = hits[0]
    return {"user_id": m["user_id"], "username": (m.get("username") or "").lstrip("@") or None,
            "first_name": m.get("first_name") or (m.get("username") or "").lstrip("@")}


def _as_member(vote_fn, chat_id, admin_user_id, admin_name, member, comment,
               rc_number, rollcall_id, action_type: str) -> dict:
    """Record an admin's /sif|/sof|/smf @member as that member's own vote.
    The undecorated vote function: the caller is already counted once."""
    fn = getattr(vote_fn, "__wrapped__", vote_fn)
    result = fn(chat_id, member["user_id"], member["first_name"], member["username"],
                comment, rc_number, rollcall_id)
    log_admin_action(chat_id, admin_user_id, admin_name, action_type,
                     target_name=member["first_name"],
                     rollcall_id=(result.get("rollcall") or {}).get("id"),
                     details=f"as member {member['user_id']}")
    result["display_name"] = result.get("user", {}).get("name") or member["first_name"]
    result["as_member"] = member["user_id"]
    return result


def check_proxy_ghost_reconfirmation_needed(chat_id: int, proxy_name: str) -> dict:
    """
    Mirror of voting.check_ghost_reconfirmation_needed but for proxies.
    Returns:
      {"needed": bool, "ghost_count": int, "absent_limit": int, "proxy_name": str}
    """
    member = _member_for_handle(chat_id, (proxy_name or "").strip())
    proxy_name = member["first_name"] if member else _validate_proxy_name(proxy_name)
    if not manager.get_ghost_tracking_enabled(chat_id):
        return {"needed": False, "ghost_count": 0, "absent_limit": 0, "proxy_name": proxy_name}
    from services.identity import combined_ghost_count
    ghost_count = (combined_ghost_count(chat_id, user_id=member["user_id"]) if member
                   else combined_ghost_count(chat_id, proxy_name=proxy_name))
    absent_limit = manager.get_absent_limit(chat_id)
    return {
        "needed": ghost_count >= absent_limit and ghost_count > 0,
        "ghost_count": ghost_count,
        "absent_limit": absent_limit,
        "proxy_name": proxy_name,
    }


def _needs_a_name(name: str) -> bool:
    """"+1", "Guest 2", "Raju+2", "Raju's friend": a place on the list, or whose
    guest it is, not who they are."""
    from services.rename import is_stand_in
    return is_stand_in(name) or bool(re.search(r"\+\s*\d|\b(friends?|guests?)\b", name, re.IGNORECASE))


def _member_called(chat_id: int, name: str, known: bool) -> str | None:
    """A member this guest name could mean. For a name new to the group the
    first name is enough ("Carol" and Carol Smith)."""
    want = name.casefold()
    for m in db.get_active_members(chat_id) or []:
        shown = " ".join((m.get("first_name") or "").split())
        if want == shown.casefold() or (not known and shown and want == shown.split()[0].casefold()):
            return shown
    return None


def _check_guest_name(chat_id: int, rc, name: str, by_admin: bool = True) -> None:
    """In any doubt who a guest is, add nobody and ask, with an example
    (owner, 2026-12-28). Never a guess: a guest filed under the wrong person
    takes that person's games, no-shows and dues. The note is only a note.

    No doubt: someone already on this list, or a name an admin has settled
    (merged into a member, renamed to, or marked a guest of their own)."""
    from services.rename import _known_guest, is_stand_in
    want = name.casefold()
    if any(isinstance(u.user_id, str) and u.user_id.casefold() == want for u in rc.allNames):
        return
    known = _known_guest(chat_id, name) is not None
    if _needs_a_name(name) and (not known or is_stand_in(name) or re.search(r"\+\s*\d", name)):
        ask = f"Please add each guest by their own name instead of '{name}', e.g. "
        raise guestNameNeeded(ask + "Raju.", ask + "{cmd} Raju. No need to say whose guest it is: "
                                                   "the bot notes who added them.")
    # A visitor on the group link types their own name; only an admin is adding
    # someone who may be a member.
    member = _member_called(chat_id, name, known) if by_admin else None
    if member is None or _settled(chat_id, want):
        return
    ask = f"There is a member called {member}. If you mean them, "
    other = "If it's someone else, add more of their name, e.g. "
    raise guestNameNeeded(ask + f"use their @username. {other}{name} K.",
                          ask + "send {cmd} @username (type @ and pick them). " + other + "{cmd} " + f"{name} K.")


def _settled(chat_id: int, want: str) -> bool:
    links = db.list_identity_links(chat_id, status="linked") or []
    return (any(ln["alias_proxy_name"].casefold() == want
                or (ln.get("renamed") and (ln.get("canonical_proxy_name") or "").casefold() == want) for ln in links)
            or any(ln["alias_proxy_name"].casefold() == want
                   for ln in db.list_identity_links(chat_id, status="standalone") or []))


def check_guest_name(chat_id: int, name: str, rc_number: int = 0) -> None:
    """_check_guest_name before anything else is asked about them (/sif's
    no-show warning). A member's @username is no doubt at all."""
    name = (name or "").strip()
    if _member_for_handle(chat_id, name) is None:
        _check_guest_name(chat_id, resolve_rollcall_ref(chat_id, rc_number)[1], _validate_proxy_name(name))


async def set_in_for(
    chat_id: int,
    admin_user_id: int,
    admin_name: str,
    proxy_name: str,
    comment: str | None = None,
    rc_number: int = 0,
    rollcall_id: int | None = None,
    *,
    allow_member: bool = False,
) -> dict:
    """
    Admin adds a proxy user to the IN list. Returns same shape as
    voting.vote_in plus an `proxy_owner` field for the admin.

    Raises:
      rollCallNotStarted, incorrectParameter, parameterMissing,
      duplicateProxy (already in/waiting), repeatlyName (collides
      with a different proxy already on the lists).
    """
    proxy_name = (proxy_name or "").strip()

    async with manager.get_chat_write_lock(chat_id):
        return set_in_for_locked(chat_id, admin_user_id, admin_name, proxy_name,
                                 comment, rc_number, rollcall_id, allow_member=allow_member)


@_app_usage.counts_vote
def set_in_for_locked(chat_id, admin_user_id, admin_name, proxy_name, comment=None,
                      rc_number: int = 0, rollcall_id: int | None = None, *, allow_member: bool = False) -> dict:
    """set_in_for's body for a caller already holding the chat write lock."""
    # Only an admin's /sif|/sof|/smf may stand in for a member: an anonymous
    # guest vote on the group link (services/web) typing "@ravi" must never
    # cast Ravi's vote — it becomes a guest called "ravi".
    member = _member_for_handle(chat_id, (proxy_name or "").strip()) if allow_member else None
    if member is not None:
        from services import voting as _voting
        return _as_member(_voting.vote_in_locked, chat_id, admin_user_id, admin_name, member,
                          comment, rc_number, rollcall_id, "sif")
    proxy_name = _validate_proxy_name(proxy_name)
    rc_number, rc = resolve_rollcall_ref(chat_id, rc_number, rollcall_id)
    _check_guest_name(chat_id, rc, proxy_name, by_admin=allow_member)
    proxy_name = _known_spelling(chat_id, rc, proxy_name)

    # Pre-check matches the bot handler: hard-stop if this proxy is
    # already on IN or WAIT lists (a clearer message than the generic
    # duplicateProxy raise the addIn path produces).
    already_present = any(
        u.name == proxy_name and isinstance(u.user_id, str)
        for u in rc.inList + rc.waitList
    )
    if already_present:
        raise duplicateProxy(
            f"'{proxy_name}' is already IN or WAITING for '{rc.title}'."
        )

    user = User(proxy_name, None, proxy_name, rc.allNames)
    user.comment = clean_comment(comment)
    rc.set_proxy_owner(user.user_id, admin_user_id)

    result = rc.addIn(user)

    log_admin_action(
        chat_id, admin_user_id, admin_name,
        "sif", target_name=proxy_name,
        rollcall_id=getattr(rc, "id", None), details=rc.title,
    )
    from services import buzz_mute
    buzz_mute.answer_for_proxy(chat_id, proxy_name)

    if result in ("AB", "AW"):
        raise duplicateProxy("No duplicate proxy please :-), Thanks!")
    if result == "AA":
        raise repeatlyName("That name already exists!")

    action = "waitlisted" if result in ("AC", "AUW") else "added"
    return {
        "action": action,
        "rollcall": serialize_rollcall(rc, rc_number),
        "user": serialize_user(user),
        "proxy_owner_id": admin_user_id,
        # The name it was recorded under (the group's spelling) — what every
        # announcement says, not the text that was typed.
        "display_name": proxy_name,
        "rc_number_1based": rc_number + 1,
        # Already in this list: only the note changed (added, edited or
        # cleared). Announce it as that — not as a fresh vote.
        "note_only": isinstance(result, str) and result in ("AU", "AUW"),
    }


async def set_out_for(
    chat_id: int,
    admin_user_id: int,
    admin_name: str,
    proxy_name: str,
    comment: str | None = None,
    rc_number: int = 0,
    rollcall_id: int | None = None,
    *,
    allow_member: bool = False,
) -> dict:
    """
    Admin moves a proxy to the OUT list (or adds them there fresh).
    If the proxy was previously IN and a waitlister exists, the waitlister
    is promoted; the promoted user is included in `promoted` so the
    adapter can announce / DM them.

    Returns the same shape as `voting.vote_out`.
    """
    proxy_name = (proxy_name or "").strip()

    async with manager.get_chat_write_lock(chat_id):
        return set_out_for_locked(chat_id, admin_user_id, admin_name, proxy_name,
                                  comment, rc_number, rollcall_id, allow_member=allow_member)


@_app_usage.counts_vote
def set_out_for_locked(chat_id, admin_user_id, admin_name, proxy_name, comment=None,
                       rc_number: int = 0, rollcall_id: int | None = None, *, allow_member: bool = False) -> dict:
    """set_out_for's body for a caller already holding the chat write lock."""
    # Only an admin's /sif|/sof|/smf may stand in for a member: an anonymous
    # guest vote on the group link (services/web) typing "@ravi" must never
    # cast Ravi's vote — it becomes a guest called "ravi".
    member = _member_for_handle(chat_id, (proxy_name or "").strip()) if allow_member else None
    if member is not None:
        from services import voting as _voting
        return _as_member(_voting.vote_out_locked, chat_id, admin_user_id, admin_name, member,
                          comment, rc_number, rollcall_id, "sof")
    proxy_name = _validate_proxy_name(proxy_name)
    rc_number, rc = resolve_rollcall_ref(chat_id, rc_number, rollcall_id)
    _check_guest_name(chat_id, rc, proxy_name, by_admin=allow_member)
    proxy_name = _known_spelling(chat_id, rc, proxy_name)
    user = User(proxy_name, None, proxy_name, rc.allNames)
    user.comment = clean_comment(comment)

    # By id (a guest's is the name): a member called the same is someone else.
    was_in = any(u.user_id == user.user_id for u in rc.inList)

    result = rc.addOut(user)

    log_admin_action(
        chat_id, admin_user_id, admin_name,
        "sof", target_name=proxy_name,
        rollcall_id=getattr(rc, "id", None), details=rc.title,
    )
    from services import buzz_mute
    buzz_mute.answer_for_proxy(chat_id, proxy_name)

    if result == "AB":
        raise duplicateProxy("No duplicate proxy please :-), Thanks!")
    if result == "AA":
        raise repeatlyName("That name already exists!")

    promoted = None
    action = "added"
    rc_db_id = _rc_db_id(rc)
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
        "proxy_owner_id": admin_user_id,
        # The name it was recorded under (the group's spelling) — what every
        # announcement says, not the text that was typed.
        "display_name": proxy_name,
        "rc_number_1based": rc_number + 1,
        # Already in this list: only the note changed (added, edited or
        # cleared). Announce it as that — not as a fresh vote.
        "note_only": isinstance(result, str) and result in ("AU", "AUW"),
    }


async def set_maybe_for(
    chat_id: int,
    admin_user_id: int,
    admin_name: str,
    proxy_name: str,
    comment: str | None = None,
    rc_number: int = 0,
    rollcall_id: int | None = None,
    *,
    allow_member: bool = False,
) -> dict:
    """Admin moves a proxy to MAYBE. Same promotion semantics as set_out_for."""
    proxy_name = (proxy_name or "").strip()

    async with manager.get_chat_write_lock(chat_id):
        return set_maybe_for_locked(chat_id, admin_user_id, admin_name, proxy_name,
                                    comment, rc_number, rollcall_id, allow_member=allow_member)


@_app_usage.counts_vote
def set_maybe_for_locked(chat_id, admin_user_id, admin_name, proxy_name, comment=None,
                         rc_number: int = 0, rollcall_id: int | None = None, *, allow_member: bool = False) -> dict:
    """set_maybe_for's body for a caller already holding the chat write lock."""
    # Only an admin's /sif|/sof|/smf may stand in for a member: an anonymous
    # guest vote on the group link (services/web) typing "@ravi" must never
    # cast Ravi's vote — it becomes a guest called "ravi".
    member = _member_for_handle(chat_id, (proxy_name or "").strip()) if allow_member else None
    if member is not None:
        from services import voting as _voting
        return _as_member(_voting.vote_maybe_locked, chat_id, admin_user_id, admin_name, member,
                          comment, rc_number, rollcall_id, "smf")
    proxy_name = _validate_proxy_name(proxy_name)
    rc_number, rc = resolve_rollcall_ref(chat_id, rc_number, rollcall_id)
    _check_guest_name(chat_id, rc, proxy_name, by_admin=allow_member)
    proxy_name = _known_spelling(chat_id, rc, proxy_name)
    user = User(proxy_name, None, proxy_name, rc.allNames)
    user.comment = clean_comment(comment)

    # By id (a guest's is the name): a member called the same is someone else.
    was_in = any(u.user_id == user.user_id for u in rc.inList)

    result = rc.addMaybe(user)

    log_admin_action(
        chat_id, admin_user_id, admin_name,
        "smf", target_name=proxy_name,
        rollcall_id=getattr(rc, "id", None), details=rc.title,
    )
    from services import buzz_mute
    buzz_mute.answer_for_proxy(chat_id, proxy_name)

    if result == "AB":
        raise duplicateProxy("No duplicate proxy please :-), Thanks!")
    if result == "AA":
        raise repeatlyName("That name already exists!")

    promoted = None
    action = "added"
    rc_db_id = _rc_db_id(rc)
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
        "proxy_owner_id": admin_user_id,
        # The name it was recorded under (the group's spelling) — what every
        # announcement says, not the text that was typed.
        "display_name": proxy_name,
        "rc_number_1based": rc_number + 1,
        # Already in this list: only the note changed (added, edited or
        # cleared). Announce it as that — not as a fresh vote.
        "note_only": isinstance(result, str) and result in ("AU", "AUW"),
    }
