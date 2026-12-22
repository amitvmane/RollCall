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
