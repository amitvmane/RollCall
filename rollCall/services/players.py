"""Who played, put right after a game has ended (dues).

Someone who came along without voting used to be reachable only for a penalty,
or after settling, when the others' share no longer went down (owner,
2026-12-29). Here they go on the game's IN list, because they played: the
split, penalties, the collector, late marks and every stat follow by
themselves.

What was added is remembered per game in system_config ("played:<game>"), with
the list they were on before, so it can be undone until the game is settled:
{"on": {key: {"name", "was", "comment", "owner", "review"}}, "forgiven": [key]}.
Callers hold the chat write lock.
"""
import json
from types import SimpleNamespace

import db
from exceptions import incorrectParameter, nameTaken, parameterMissing
from rollcall_manager import manager
from services import dues as dues_svc

CONFIG_KEY = "played:"


def _book(rollcall_id: int) -> dict:
    try:
        book = json.loads(db.get_system_config(f"{CONFIG_KEY}{rollcall_id}") or "{}")
    except (ValueError, TypeError):
        book = {}
    return {"on": book.get("on") or {}, "forgiven": book.get("forgiven") or []}


def _save(rollcall_id: int, book: dict) -> None:
    db.set_system_config(f"{CONFIG_KEY}{rollcall_id}", json.dumps(book, ensure_ascii=False))


def key_of(row: dict) -> str:
    """One person on one game's list, as buttons and the web name them."""
    guest = row.get("proxy_name")
    return f"p{guest.casefold()}" if guest is not None else f"u{row['user_id']}"


def _in_rows(rollcall_id: int) -> dict:
    return {key_of(r): r for r in db.get_rollcall_in_users(rollcall_id)}


def added(rollcall_id: int) -> dict:
    """{key: name} of the people added after the game who are still IN."""
    on = _book(rollcall_id)["on"]
    if not on:
        return {}
    rows = _in_rows(rollcall_id)
    chat_id = (db.get_rollcall(rollcall_id) or {}).get("chat_id") or 0
    return {k: dues_svc.name_of(chat_id, {
        "user_id": None if rows[k].get("proxy_name") is not None else rows[k]["user_id"],
        "member_name": rows[k].get("proxy_name") or rows[k].get("first_name") or on[k]["name"]}) for k in on if k in rows}


def _new_person(chat_id: int, typed: str) -> dict:
    """Someone typed in: a member's @username, else a guest under the name and
    spelling /sif would record."""
    from services import proxy
    typed = (typed or "").strip()
    member = proxy._member_for_handle(chat_id, typed)
    if member is not None:
        return {"user_id": member["user_id"], "member_name": member["first_name"]}
    nobody = SimpleNamespace(allNames=[], inList=[], outList=[], maybeList=[], waitList=[])
    name = proxy._validate_proxy_name(typed)
    if name.isdigit():
        raise parameterMissing("Send the player's name, not a number.")
    check = getattr(proxy, "_check_guest_name", None)
    if check is not None:
        check(chat_id, nobody, name)
    return {"user_id": None, "member_name": proxy._known_spelling(chat_id, nobody, name)}


def require_free_name(rollcall_id: int, who: dict) -> None:
    """A typed guest needs a name nobody who played has (services/common.
    require_own_name): two called Amit would share one line of the split. The
    same guest typed again is told they're on the list already."""
    if who["user_id"] is not None:
        return
    want = who["member_name"].casefold()
    for r in db.get_rollcall_in_users(rollcall_id):
        if r.get("proxy_name") is None and (r.get("first_name") or "").strip().casefold() == want:
            raise nameTaken(f'{who["member_name"]} already played this game. '
                            f'For somebody else, use a different name, like "{who["member_name"]}-K".')


@db.atomic
def add(chat_id: int, rollcall_id: int, admin_uid: int, admin_name: str, *, user_id: int | None = None,
        guest: str | None = None, new_name: str | None = None) -> dict:
    """Put someone on an ended, unsettled game's IN list: they played.
    user_id / guest: one of dues.penalty_addable; new_name: typed.
    Returns {name, in_count}."""
    row = dues_svc._unsettled_game_or_raise(chat_id, rollcall_id)
    if new_name is not None:
        who = _new_person(chat_id, new_name)
        require_free_name(rollcall_id, who)
    elif user_id is None and not guest:
        raise parameterMissing("Say who played.")
    else:
        who = {"user_id": user_id, "member_name": guest or str(user_id)}
    want = dues_svc.ledger_key(chat_id, who["user_id"], who["member_name"])
    # As the group knows them: a merged guest name is that person.
    known = next((o for o in dues_svc.penalty_addable(chat_id, rollcall_id, limit=5000) if o["_key"] == want), None)
    if known is not None:
        who = {"user_id": known["user_id"], "member_name": known["member_name"]}
    elif any(dues_svc.ledger_key(chat_id, None if r.get("proxy_name") is not None else r["user_id"],
                                 r.get("proxy_name") or "") == want for r in db.get_rollcall_in_users(rollcall_id)):
        raise incorrectParameter(f"{who['member_name']} is already on the list for this game.")
    elif new_name is None or who["user_id"] is not None:
        raise incorrectParameter("That person isn't in this group.")
    name = _put_in(chat_id, rollcall_id, who, bool(row.get("absent_marked")))
    # Fined for being late before they were listed: that is a late arrival now.
    late = {t["name"] for t in db.get_penalty_tiers(chat_id)
            if not t.get("is_ditch") and t.get("late_minutes_threshold") is not None}
    if any(p["key"] == want and p["tier"] in late for p in dues_svc.standing_penalties(chat_id, rollcall_id)):
        from services import late_arrivals as late_svc
        late_svc.set_late(chat_id, rollcall_id, user_id=who["user_id"],
                          proxy_name=None if who["user_id"] is not None else who["member_name"],
                          late=True, marked_by=admin_uid)
    db.log_admin_action(chat_id, admin_uid, admin_name, "add_player", target_name=name, rollcall_id=rollcall_id,
                        details=dues_svc.game_name(chat_id, row.get("title"), rollcall_id))
    return {"name": dues_svc.name_of(chat_id, {**who, "member_name": name}),
            "in_count": len(db.get_rollcall_in_users(rollcall_id))}


def _put_in(chat_id: int, rollcall_id: int, who: dict, review_done: bool) -> str:
    from services import ghost as ghost_svc
    uid, name = who["user_id"], who["member_name"]
    ident = uid if uid is not None else name
    if ident in ghost_svc.recorded(rollcall_id):
        raise incorrectParameter(f"{name} is marked a no-show for this game. Take that off first.")
    before = db.get_list_entry(rollcall_id, user_id=uid, name=name) or {}
    if uid is not None:
        info = db.get_member_display_info(chat_id, uid) or {}
        name = info.get("first_name") or before.get("name") or name
        db.add_or_update_user(rollcall_id, uid, name, info.get("username"), "in", before.get("comment") or "")
    else:
        name = before.get("name") or name       # the spelling already on this game
        db.add_or_update_proxy_user(rollcall_id, name, "in", before.get("comment") or "",
                                    proxy_owner_id=before.get("proxy_owner_id"))
    book = _book(rollcall_id)
    book["on"][key_of({"user_id": uid, "proxy_name": None if uid is not None else name})] = {
        "name": name, "was": before.get("status"), "comment": before.get("comment") or "",
        "owner": before.get("proxy_owner_id"), "review": review_done}
    _save(rollcall_id, book)
    return name


@db.atomic
def remove(chat_id: int, rollcall_id: int, key: str, admin_uid: int, admin_name: str) -> dict:
    """Undo add() while the game isn't settled: back to the list they were on,
    or off the game. Only people added here; an IN vote is never touched."""
    row = dues_svc._unsettled_game_or_raise(chat_id, rollcall_id)
    book, rows = _book(rollcall_id), _in_rows(rollcall_id)
    key = f"p{key[1:].casefold()}" if key.startswith("p") else key
    if key not in book["on"] or key not in rows:
        raise incorrectParameter("They aren't on the list as an added player any more.")
    was, r = book["on"][key], rows[key]
    guest = r.get("proxy_name")
    uid, name = (None, guest) if guest is not None else (r["user_id"], r.get("first_name") or was["name"])
    from services import ghost as ghost_svc
    ledger = dues_svc.ledger_key(chat_id, uid, name)
    if (uid if uid is not None else name) in ghost_svc.recorded(rollcall_id) or any(
            p["key"] == ledger for p in dues_svc.standing_penalties(chat_id, rollcall_id)):
        raise incorrectParameter(f"{name} has a penalty for this game. Take that off first.")
    if uid is not None and row.get("collector_uid") == uid:
        raise incorrectParameter(f"{name} is this game's collector. Pick someone else first.")
    from services import late_arrivals as late_svc
    late_svc.set_late(chat_id, rollcall_id, user_id=uid, proxy_name=guest, late=False, marked_by=admin_uid)
    if was.get("was"):
        if uid is not None:
            db.add_or_update_user(rollcall_id, uid, name, r.get("username"), was["was"], was.get("comment") or "")
        else:
            db.add_or_update_proxy_user(rollcall_id, name, was["was"], was.get("comment") or "",
                                        proxy_owner_id=was.get("owner"))
    else:
        db.delete_user_by_id(rollcall_id, uid if uid is not None else name)
    del book["on"][key]
    _save(rollcall_id, book)
    db.log_admin_action(chat_id, admin_uid, admin_name, "remove_player", target_name=name, rollcall_id=rollcall_id,
                        details=dues_svc.game_name(chat_id, row.get("title"), rollcall_id))
    return {"name": dues_svc.name_of(chat_id, {"user_id": uid, "member_name": name}), "in_count": len(rows) - 1}


def also_played(chat_id: int, rollcall_id: int, user_id: int | None, member_name: str) -> None:
    """Someone charged for a game already settled (dues.add_adhoc) played it
    too: their stats say so, and if the settlement is reversed they share it."""
    want = dues_svc.ledger_key(chat_id, user_id, member_name)
    if any(dues_svc.ledger_key(chat_id, None if r.get("proxy_name") is not None else r["user_id"],
                               r.get("proxy_name") or "") == want for r in db.get_rollcall_in_users(rollcall_id)):
        return
    from services import ghost as ghost_svc
    if (user_id if user_id is not None else member_name) in ghost_svc.recorded(rollcall_id):
        return              # the review decided they didn't come: charged only
    row = db.get_rollcall(rollcall_id) or {}
    _put_in(chat_id, rollcall_id, {"user_id": user_id, "member_name": member_name}, bool(row.get("absent_marked")))
    forgive(chat_id, rollcall_id)


def forgive(chat_id: int, rollcall_id: int) -> None:
    """The no-show review forgives an old absence of everyone who came. People
    added after it was answered get theirs when the game is settled, once."""
    book = _book(rollcall_id)
    rows = _in_rows(rollcall_id)
    due = [k for k, v in book["on"].items() if v.get("review") and k in rows and k not in book["forgiven"]]
    if not due:
        return
    if manager.get_ghost_tracking_enabled(chat_id):
        from services import ghost as ghost_svc
        ghost_svc.forgive_attendees(chat_id, rollcall_id, [rows[k] for k in due], set())
    book["forgiven"] += due
    _save(rollcall_id, book)
