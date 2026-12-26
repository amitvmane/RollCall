"""Renaming the people in a group — one service behind /rename and the web.

A member's name comes from their own Telegram account and is refreshed on
every message, so a name an admin gives them is stored beside it:
`chat_members.custom_name` is the group's name for them, `tg_name` the
account's own, `first_name` always the one to show. Every reader of
`first_name` therefore just works, and db.upsert_chat_member keeps it that
way. It is per group: other groups are not affected.

A guest (/sif name) IS their name. History is never rewritten (see
services/identity): the old name is linked to the new one, so stats, dues and
no-shows follow, and only open rollcalls are re-filed. The link is marked
`renamed`, so typing the old name again means the same person
(services/proxy._known_spelling).

The money ledger is never touched; it finds people by id or through the link.
"""
from __future__ import annotations

import json
import logging
from typing import Optional

import db
from exceptions import incorrectParameter, parameterMissing
from rollcall_manager import manager
from services.common import rc_db_id
from utils.text import clean_guest_text

MAX_LEN = 40   # services/proxy._MAX_PROXY_NAME_LEN


def _clean(name: str) -> str:
    name = clean_guest_text((name or "").strip().lstrip("@"), "name")
    if not name:
        raise parameterMissing("Type the new name.")
    if len(name) > MAX_LEN:
        raise incorrectParameter(f"That name is too long (max {MAX_LEN} characters).")
    return name


def find(chat_id: int, text: str) -> dict:
    """Who a typed name means: {"user_id"} or {"guest"}. "@username" is exact;
    a plain name must fit one person only — a rename is never a guess."""
    text = " ".join((text or "").split())
    if not text:
        raise parameterMissing("Say who to rename.")
    members = db.get_active_members(chat_id) or []
    if text.startswith("@"):
        want = text[1:].casefold()
        for m in members:
            if (m.get("username") or "").lstrip("@").casefold() == want:
                return {"user_id": m["user_id"]}
        raise incorrectParameter(f"I don't know {text[1:]} in this group.")
    want = text.casefold()
    hits = [m for m in members if (m.get("first_name") or "").casefold() == want]
    guest = _known_guest(chat_id, text)
    if len(hits) + bool(guest) > 1:
        raise incorrectParameter(
            f"More than one person is called '{text}'. Use @username, or reply to one of their messages.")
    if hits:
        return {"user_id": hits[0]["user_id"]}
    if guest:
        return {"guest": guest}
    raise incorrectParameter(f"Nobody called '{text}' in this group.")


def _known_guest(chat_id: int, name: str) -> Optional[str]:
    """The guest's name as stored, following an earlier rename; None if new."""
    want = name.casefold()
    names = db.get_all_proxy_names(chat_id) or []
    hit = name if name in names else next((n for n in names if n.casefold() == want), None)
    links = db.list_identity_links(chat_id, status="linked") or []
    for ln in links:
        if ln.get("renamed") and ln["alias_proxy_name"].casefold() == want and ln["canonical_proxy_name"]:
            return ln["canonical_proxy_name"]
    if hit is None:
        hit = next((ln["canonical_proxy_name"] for ln in links
                    if (ln["canonical_proxy_name"] or "").casefold() == want), None)
    return hit


async def rename(chat_id: int, new_name: Optional[str], *, user_id: Optional[int] = None,
                 guest: Optional[str] = None, admin_user_id: int, admin_name: str) -> dict:
    """Rename a member (user_id) or a guest. new_name None puts a member back
    to their own account's name. Returns {"old", "new", "changed"}."""
    if (user_id is None) == (guest is None):
        raise parameterMissing("Say who to rename: a member or a guest.")
    new = None if new_name is None else _clean(new_name)
    async with manager.get_chat_write_lock(chat_id):
        rcs = [rc for rc in manager.get_rollcalls(chat_id) if rc_db_id(rc)]
        with db.transaction():
            if user_id is not None:
                old, new = _member(chat_id, user_id, new)
            else:
                old, new = _guest(chat_id, rcs, guest, new, admin_user_id, admin_name)
            if old != new:
                db.log_admin_action(chat_id, admin_user_id, admin_name, "rename_user",
                                    target_name=old, details=new)
        if old != new:
            for rc in rcs:
                try:
                    if user_id is not None and getattr(rc, "collector_uid", None) == user_id:
                        rc.collector_name = new
                    rc._load_users_from_db()   # names and their labels, as after a restart
                except Exception:
                    logging.exception("rename: rollcall %s not re-read", rc_db_id(rc))
    return {"old": old, "new": new, "changed": old != new}


def _member(chat_id: int, user_id: int, new: Optional[str]) -> tuple[str, str]:
    row = db.get_member_names(chat_id, user_id)
    if row is None:
        raise incorrectParameter("That person isn't a known member of this group.")
    old = row["first_name"] or str(user_id)
    own = (row["tg_name"] if row["custom_name"] else None) or old
    if new is None or new == own:
        db.set_member_name(chat_id, user_id, own, custom=False)
        return old, own
    db.set_member_name(chat_id, user_id, new, custom=True)
    return old, new


def _guest(chat_id, rcs, typed, new, admin_user_id, admin_name) -> tuple[str, str]:
    if new is None:
        raise parameterMissing("Type the new name.")
    old = _known_guest(chat_id, " ".join((typed or "").split()))
    if not old:
        raise incorrectParameter(f"No guest called '{typed}' in this group.")
    if old == new:
        return old, new
    links = db.list_identity_links(chat_id, status="linked") or []
    by_alias = {ln["alias_proxy_name"].casefold(): ln for ln in links}
    link = by_alias.get(old.casefold())
    if link and (link["canonical_user_id"] is not None
                 or link["canonical_proxy_name"].casefold() != old.casefold()):
        into = (db._member_display_name(chat_id, link["canonical_user_id"])
                if link["canonical_user_id"] is not None else link["canonical_proxy_name"])
        raise incorrectParameter(f"'{old}' is merged into '{into}' — rename '{into}' instead.")

    # The new name must be free, or already this person's (renaming back).
    if new.casefold() != old.casefold() and _known_guest(chat_id, new):
        theirs = by_alias.get(new.casefold())
        mine = theirs and (theirs["canonical_proxy_name"] or "").casefold() == old.casefold()
        if not mine:
            raise incorrectParameter(
                f"There is already a guest called '{new}'. If they're the same person, "
                "merge the two names on the web page (Admin → Merge identities).")
    for rc in rcs:
        on = {u.user_id.casefold() for u in rc.allNames if isinstance(u.user_id, str)}
        if new.casefold() != old.casefold() and {old.casefold(), new.casefold()} <= on:
            raise incorrectParameter(f"'{old}' and '{new}' are both on '{rc.title}' — remove one of them first.")

    db.delete_identity_link(chat_id, new)          # renamed back: it leads now
    db.undiscard_identity_name(chat_id, new)
    db.merge_identity_link(chat_id, old, canonical_proxy_name=new,
                           created_by=admin_user_id, created_by_name=admin_name)
    db.mark_link_renamed(chat_id, old)
    if db.undiscard_identity_name(chat_id, old, status="standalone"):
        db.discard_identity_name(chat_id, new, created_by=admin_user_id,
                                 created_by_name=admin_name, status="standalone")
    for rc in rcs:
        db.rename_guest_on_rollcall(rc_db_id(rc), old, new, _rekey)
    db.rename_push_guest(chat_id, old, new)
    return old, new


def _rekey(text: Optional[str], old_key: str, new_key: str, new_name: str) -> Optional[str]:
    """Stored team JSON (captains, batting order, saved versions) with the
    guest's player key changed. Untouched if it isn't JSON."""
    def walk(v):
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            out = {k: walk(x) for k, x in v.items()}
            if v.get("who_key") == old_key and "name" in v:
                out["name"] = new_name
            return out
        return new_key if v == old_key else v
    try:
        return json.dumps(walk(json.loads(text)), ensure_ascii=False) if text else text
    except ValueError:
        return text
