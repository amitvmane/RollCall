"""Telling two people with the same name apart on any list — one rule.

A first name only one person on the list has is shown as is. When two or
more share it (any capitals):
  - a member with a username: "Amit (amit_k)" — no @: a label on a list
    that is posted again and again, never a tag (an @ pings them each time);
  - members without one: "Amit (1)", "Amit (2)"… in list order (if only one
    of them lacks a username, that one keeps the bare name);
  - a guest: `guest_mark` appended (" (guest)" by default; "" where the list
    already marks guests its own way, e.g. "(via /sif)").

Labels are for showing only — never store or match on them; people are
found by user id (members) or their exact guest name.
"""
from __future__ import annotations

from typing import Callable, Optional


def label_namesakes(rows: list, *, name: Callable[[dict], str],
                    is_guest: Callable[[dict], bool],
                    username: Callable[[dict], Optional[str]],
                    guest_mark: str = " (guest)") -> list[str]:
    """Labels for `rows`, in order. `username(row)` is only called for a
    member who shares their name with someone else on the list."""
    names = [(name(r) or "").strip() or "?" for r in rows]
    keys = [n.casefold() for n in names]
    count: dict = {}
    for k in keys:
        count[k] = count.get(k, 0) + 1
    handles: list = []
    bare: dict = {}
    for r, k in zip(rows, keys):
        h = None
        if count[k] > 1 and not is_guest(r):
            h = (username(r) or "").lstrip("@") or None
            if not h:
                bare[k] = bare.get(k, 0) + 1
        handles.append(h)
    seq: dict = {}
    out = []
    for r, n, k, h in zip(rows, names, keys, handles):
        if count[k] < 2:
            out.append(n)
        elif is_guest(r):
            out.append(n + guest_mark)
        elif h:
            out.append(f"{n} ({h})")
        else:
            seq[k] = seq.get(k, 0) + 1
            out.append(f"{n} ({seq[k]})" if bare[k] > 1 else n)
    return out


def member_username(chat_id: int, row: dict, uid_key: str = "user_id") -> Optional[str]:
    """The row's own username, else the member's from chat_members."""
    if row.get("username"):
        return row["username"]
    uid = row.get(uid_key)
    if uid is None:
        return None
    import db
    info = db.get_member_display_info(chat_id, int(uid)) or {}
    return info.get("username")


_people_cache: dict = {}


def person_label(chat_id: int, user_id, name: Optional[str]) -> str:
    """One person's label for the whole group, the same on every dues screen
    and message: their name, or, when a member or a guest with dues has it
    too, "Amit (amit_k)" / "Amit (1)" / "Amit (guest)". (label_namesakes only
    knows the list in hand, so its (1) and (2) could swap between two.)"""
    import db
    name = (name or "").strip() or "?"
    seq, held = db.write_seq(), _people_cache.get(chat_id)
    if held is None or held[0] != seq:
        held = (seq, *_people(chat_id))
        _people_cache[chat_id] = held
        while len(_people_cache) > 64:
            _people_cache.pop(next(iter(_people_cache)))
    _, members, guests = held
    key = name.casefold()
    same = members.get(key, {})
    if user_id is None:
        return f"{name} (guest)" if same else name
    if key not in guests and not set(same) - {user_id}:
        return name
    handle = same[user_id] if user_id in same else member_username(chat_id, {"user_id": user_id})
    if handle:
        return f"{name} ({handle.lstrip('@')})"
    bare = sorted({u for u, h in same.items() if not h} | {user_id})
    return f"{name} ({bare.index(user_id) + 1})" if len(bare) > 1 else name


def _people(chat_id: int) -> tuple[dict, set]:
    """({name: {user id: username}} of members and of anyone else with dues,
    {names of guests with dues}), names casefolded. A guest name merged with
    a member is that member, not a namesake."""
    import db
    from services.identity import get_canonical_map
    links = get_canonical_map(chat_id)
    members: dict = {}
    guests: set = set()
    known = set()
    for r in db.get_member_names_for_labels(chat_id):
        known.add(r["user_id"])
        members.setdefault((r["first_name"] or "").strip().casefold(), {})[r["user_id"]] = r["username"]
    for r in db.get_dues_people(chat_id):
        n = (r["member_name"] or "").strip().casefold()
        if r["user_id"] is None:
            to = links.get(n) or {"kind": "proxy", "proxy_name": n}
            if to["kind"] != "user":
                guests.add((to["proxy_name"] or "").strip().casefold())
        elif r["user_id"] not in known:
            members.setdefault(n, {})[r["user_id"]] = None
    return members, guests
