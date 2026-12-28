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

A rename means "the same person". When one name turns out to be two people,
`split` gives the picked games to the other one: the only place a past game's
guest name is rewritten. A stand-in ("+1") is nobody's name: renaming it names
the person in one game only. Dues follow as opposite rows, never edits.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Optional

import db
from exceptions import incorrectParameter, parameterMissing
from rollcall_manager import manager
from services import guest_ids
from services.common import rc_db_id
from utils.text import clean_guest_text

# "/sif +1 ravi" is stored as "+1" (ravi is the comment): not a person's
# name but whoever was brought along that day, so each game's is someone else.
_STAND_IN = re.compile(r"[\W\d_]+|(guest|friend|player)[\W\d_]*", re.IGNORECASE)


def is_stand_in(name: str) -> bool:
    return bool(_STAND_IN.fullmatch((name or "").strip()))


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
    if guest is not None and new and is_stand_in(_known_guest(chat_id, " ".join(guest.split())) or ""):
        got = games(chat_id, guest)
        rows = got["games"]
        if rows and new.casefold() != got["guest"].casefold():
            g = next((g for g in rows if g["open"]), rows[0])      # newest open one, else the latest
            done = await split(chat_id, guest, new, [g["rollcall_id"]], admin_user_id=admin_user_id,
                               admin_name=admin_name, all_games=True)
            return {"old": got["guest"], "new": done["other"], "changed": True, "past_games": 0,
                    "only_game": g["title"]}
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
            if guest is not None:
                guest_ids.follow(chat_id)
        if old != new:
            for rc in rcs:
                try:
                    if user_id is not None and getattr(rc, "collector_uid", None) == user_id:
                        rc.collector_name = new
                    rc._load_users_from_db()   # names and their labels, as after a restart
                except Exception:
                    logging.exception("rename: rollcall %s not re-read", rc_db_id(rc))
    return {"old": old, "new": new, "changed": old != new,
            "past_games": len([g for g in games(chat_id, new)["games"] if not g["open"]])
            if guest is not None and old != new else 0}


def games(chat_id: int, guest: str) -> dict:
    """The games on record for one guest, all their names together, newest
    first: {"guest", "games": [{rollcall_id, title, day, name, status, open}]}"""
    from services import review
    who = _person(chat_id, guest)
    tz = review._group_tz(chat_id)
    out = {}
    for r in db.get_guest_games(chat_id, who["names"]):
        out.setdefault(r["id"], {
            "rollcall_id": r["id"], "title": r["title"] or "Rollcall",
            "day": str(review.game_day(r, tz) or ""), "name": r["guest"], "status": r["status"],
            "open": bool(r["is_active"])})
    return {"guest": who["guest"], "games": list(out.values())}


def _person(chat_id: int, guest: str) -> dict:
    from services.identity import get_alias_group
    known = _known_guest(chat_id, " ".join((guest or "").split()))
    if not known:
        raise incorrectParameter(f"No guest called '{guest}' in this group.")
    group = get_alias_group(chat_id, proxy_name=known)
    if group["kind"] == "user":
        raise incorrectParameter(f"'{known}' is merged into {group['display_name']} — undo that merge first "
                                 "(web page: Admin → Merge identities).")
    return {"guest": group["proxy_name"], "names": [group["proxy_name"], *group["aliases"]]}


async def split(chat_id: int, guest: str, other: str, rollcall_ids, *,
                admin_user_id: int, admin_name: str, all_games: bool = False) -> dict:
    """One guest name was two people: the picked games are `other`'s, the rest
    stay with `guest`. Votes, no-shows, late marks, team spots and the dues of
    those games move; an entry with no game stays with the name it was written
    under. Returns {"guest", "other", "moved", "guest_balance", "other_balance"}."""
    other = _clean(other)
    picked = {int(i) for i in rollcall_ids}
    if not picked:
        raise parameterMissing("Pick the games that were someone else's.")
    async with manager.get_chat_write_lock(chat_id):
        who = _person(chat_id, guest)
        lead = who["guest"]
        if other.casefold() == lead.casefold():
            raise incorrectParameter("Give the other person a different name.")
        shared = other.casefold() in {n.casefold() for n in who["names"]}    # one of their names today
        if not shared:
            from services.identity import resolve_canonical
            to = resolve_canonical(chat_id, proxy_name=other)
            if to["kind"] == "user" or to["proxy_name"].casefold() != other.casefold():
                raise incorrectParameter(f"'{other}' is merged into someone else — use another name.")
            other = _known_guest(chat_id, other) or other
        on: dict = {}
        titles = {}
        for r in db.get_guest_games(chat_id, {*who["names"], other}):
            on.setdefault(r["id"], {})[r["guest"].casefold()] = r["guest"]
            titles[r["id"]] = r["title"]
        key, mine = other.casefold(), {n.casefold() for n in who["names"]}
        theirs = {i for i, names in on.items() if mine & set(names)}
        if picked - theirs:
            raise incorrectParameter(f"{lead} isn't on one of those games — open the list again.")
        if picked == theirs and not shared and not all_games:
            raise incorrectParameter("Those are all their games — rename them instead.")
        moves = []                                     # (game, from, to)
        for i in sorted(theirs):
            if key in on[i] and len(on[i]) > 1:        # both on that list: each keeps their own
                if i in picked and not shared:
                    raise incorrectParameter(f"{other} is already on '{titles[i]}' — leave that game out.")
                continue
            names = list(on[i].values())
            if i in picked and key not in on[i]:
                if len(names) > 1:
                    raise incorrectParameter(f"{lead} is on '{titles[i]}' twice — leave that game out.")
                moves.append((i, names[0], other))
            elif i not in picked and key in on[i]:
                moves.append((i, names[0], lead))
        with db.transaction():
            if shared:
                db.delete_identity_link(chat_id, other)
            db.undiscard_identity_name(chat_id, other)
            for i, old, new in moves:
                db.rename_guest_on_rollcall(i, old, new, _rekey)
                db.refile_guest_marks(chat_id, i, old, new)
                _move_dues(chat_id, i, mine - {key} if new == other else {key}, new, admin_user_id, admin_name)
            db.log_admin_action(chat_id, admin_user_id, admin_name, "split_guest",
                                target_name=lead, details=_trace(other, picked, moves))
            guest_ids.follow(chat_id)
        for rc in manager.get_rollcalls(chat_id):
            if rc_db_id(rc) in {m[0] for m in moves}:
                try:
                    rc._load_users_from_db()
                except Exception:
                    logging.exception("split: rollcall %s not re-read", rc_db_id(rc))
    return {"guest": lead, "other": other, "moved": len(picked),
            "guest_balance": db.get_dues_balance(chat_id, member_name=lead),
            "other_balance": db.get_dues_balance(chat_id, member_name=other)}


def _trace(other: str, picked: set, moves: list) -> str:
    """What the audit log keeps: enough to check a split, or to put it back.
    "Mohn: 2 games (12, 15). Re-filed Mohn K → Mohn: 12, 15"."""
    by: dict = {}
    for i, old, new in moves:
        by.setdefault((old, new), []).append(str(i))
    text = f"{other}: {len(picked)} game{'s' if len(picked) != 1 else ''} ({', '.join(map(str, sorted(picked)))})"
    return text + "".join(f". Re-filed {old} → {new}: {', '.join(ids)}" for (old, new), ids in by.items())


def _move_dues(chat_id, rollcall_id, from_keys, new, uid, admin_name) -> None:
    """A game's dues, from one guest to another: each kind of row is written
    back under the old name and again under the new, so the game still
    settles, reverses and adds up as before."""
    nets: dict = {}
    for e in db.get_dues_entries_for_rollcall(rollcall_id):
        name = e.get("member_name") or ""
        if e.get("user_id") is None and name.casefold() in from_keys:
            k = (name, e["entry_type"], e.get("memo"))
            nets[k] = nets.get(k, 0) + e["amount"]
    for (name, kind, memo), net in nets.items():
        if net:
            db.add_dues_entry(chat_id, rollcall_id, None, name, kind, -net, memo, uid, admin_name)
            db.add_dues_entry(chat_id, rollcall_id, None, new, kind, net, memo, uid, admin_name)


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
