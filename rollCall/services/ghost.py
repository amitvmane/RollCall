"""
Ghost tracking services — toggle, set limit, clear, leaderboard, and the
post-session review itself.

Wraps manager + db ghost ops, returns plain dicts, no Telegram formatting.

The review logic (who can be marked, what marking one costs, who gets
forgiven) lived in handlers/ghost.py, which imports bot_state and therefore
telebot — unreachable from the REST API without dragging the bot in. It is
platform-agnostic logic, so it belongs here; handlers/ghost.py now delegates,
and the web review UI calls the same functions rather than reimplementing the
rules and drifting from them.
"""

import logging
from typing import Optional

from exceptions import incorrectParameter
from rollcall_manager import manager
from db import (
    add_ghost_event,
    decrement_ghost_count,
    get_ghost_count,
    get_ghost_count_by_proxy_name,
    get_ghost_event_identities,
    get_ghost_leaderboard,
    get_rollcall_in_users,
    get_rollcall_out_users,
    get_user_ghost_count_by_name,
    increment_ghost_count,
    log_admin_action,
    mark_rollcall_absent_done,
    reset_all_ghost_counts,
    reset_ghost_count,
    update_chat_settings,
)


def get_ghost_settings(chat_id: int) -> dict:
    """Return current ghost tracking settings for a chat."""
    return {
        "ghost_tracking_enabled": manager.get_ghost_tracking_enabled(chat_id),
        "absent_limit": manager.get_absent_limit(chat_id),
    }


def toggle_ghost_tracking(
    chat_id: int,
    enabled: bool,
    admin_user_id: int,
    admin_name: str,
) -> dict:
    """Enable or disable ghost tracking for a chat."""
    manager.set_ghost_tracking_enabled(chat_id, enabled)
    log_admin_action(chat_id, admin_user_id, admin_name,
                     "toggle_ghost_tracking",
                     details="on" if enabled else "off")
    return get_ghost_settings(chat_id)


def set_absent_limit(
    chat_id: int,
    limit: int,
    admin_user_id: int,
    admin_name: str,
) -> dict:
    """Set the ghost absence threshold for a chat (must be >= 1)."""
    if not 1 <= limit <= 1000:
        raise incorrectParameter("The absence limit must be between 1 and 1000.")
    manager.set_absent_limit(chat_id, limit)
    log_admin_action(chat_id, admin_user_id, admin_name,
                     "set_absent_limit", details=str(limit))
    return get_ghost_settings(chat_id)


def _person_resolver(chat_id: int):
    """fn(user_id=… | proxy_name=…) → (key, user_id | None, [guest names]):
    every record one person's no-shows can sit under — their own, plus any
    guest name merged with it. The 👻 board, /stats and the reconfirm prompt
    all add these up, so clearing or forgiving must look at all of them too.
    One query, then in memory."""
    from services import identity as identity_svc
    links = identity_svc.get_canonical_map(chat_id)
    merged: dict = {}

    def _key(c):
        return ("u", c["user_id"]) if c["kind"] == "user" else ("p", (c["proxy_name"] or "").casefold())
    for alias, c in links.items():
        merged.setdefault(_key(c), []).append(alias)

    def person(user_id=None, proxy_name=None):
        c = None if proxy_name is None else links.get(proxy_name.lower())
        if c is None:
            c = {"kind": "user" if proxy_name is None else "proxy",
                 "user_id": user_id, "proxy_name": proxy_name}
        names, seen = [], set()
        for n in [proxy_name, c["proxy_name"], *merged.get(_key(c), [])]:
            if n and n.casefold() not in seen:
                seen.add(n.casefold())
                names.append(n)
        return _key(c), (c["user_id"] if c["kind"] == "user" else None), names
    return person


def clear_absent(
    chat_id: int,
    admin_user_id: int,
    admin_name: str,
    target_user_id: Optional[int] = None,
    proxy_name: Optional[str] = None,
) -> dict:
    """
    Clear ghost count for one user/proxy or ALL users in the chat.

    - Pass target_user_id (int) to clear one real user.
    - Pass proxy_name (str) to clear one proxy.
    - Pass neither to clear everyone (full reset).

    One person is cleared under every name merged with them: the board shows
    the sum, so clearing one row only would leave the rest on it.

    Returns {"cleared": True}.
    """
    if target_user_id is None and proxy_name is None:
        reset_all_ghost_counts(chat_id)
    else:
        person = _person_resolver(chat_id)
        _, uid, names = (person(user_id=target_user_id) if target_user_id is not None
                         else person(proxy_name=proxy_name))
        if uid is not None:
            reset_ghost_count(chat_id, uid)
        for name in names:
            reset_ghost_count(chat_id, -1, proxy_name=name)

    log_admin_action(chat_id, admin_user_id, admin_name,
                     "clear_absent",
                     details=(
                         f"user:{target_user_id}" if target_user_id else
                         f"proxy:{proxy_name}" if proxy_name else "all"
                     ))
    return {"cleared": True}


def find_ghost_record(chat_id: int, name: str) -> Optional[dict]:
    """
    Find a ghost record by name (exact first, then Levenshtein fuzzy fallback ≤3).

    Returns the matching record dict or None if no close match exists.
    """
    record = get_user_ghost_count_by_name(chat_id, name)
    if record:
        return record
    leaderboard = get_ghost_leaderboard(chat_id)
    best = None
    best_score = None
    try:
        from Levenshtein import distance as lev_distance
        for entry in leaderboard:
            entry_name = entry.get("user_name") or entry.get("proxy_name") or ""
            score = lev_distance(name.lower(), entry_name.lower())
            if best_score is None or score < best_score:
                best_score = score
                best = entry
    except ImportError:
        pass
    if best and best_score is not None and best_score <= 3:
        return best
    return None


def _is_guest_row(row: dict) -> bool:
    """A no-show leaderboard row is a guest's when it names one."""
    return row.get("proxy_name") is not None


def ghost_leaderboard(chat_id: int) -> list:
    """Return the ghost (no-show) leaderboard for a chat. Two people with
    one name are told apart (utils.names — "Amit (amit_k)", no @)."""
    from utils.names import label_namesakes, member_username
    rows = get_ghost_leaderboard(chat_id)
    # A guest's row carries its proxy_name (and user_id -1, the sentinel
    # ghost_records stores for guests) -- never test user_id for None here.
    names = label_namesakes(rows, name=lambda r: r.get("user_name") or r.get("proxy_name"),
                            is_guest=_is_guest_row,
                            username=lambda r: member_username(chat_id, r), guest_mark="")
    return [
        {
            "name": name,
            "user_id": None if _is_guest_row(row) else row.get("user_id"),
            "is_proxy": _is_guest_row(row),
            "ghost_count": row.get("ghost_count", 0),
        }
        for row, name in zip(rows, names)
    ]


# ── Post-session review ───────────────────────────────────────────────────────

def candidates(rollcall_id: int) -> list:
    """Everyone who can be marked a no-show for this session.

    IN members first (the usual case), then anyone who ended up OUT. A
    drop-out so late that no replacement could be arranged leaves the side
    short exactly like a no-show does, and every ghost path used to read the
    IN list only, so it could not be recorded at all.

    Each row carries `was_out` so a caller can present the two groups
    differently — marking someone who pulled out is a judgement call, not the
    default.
    """
    rows = []
    seen = set()
    for u in get_rollcall_in_users(rollcall_id):
        ident = u.get("proxy_name") or u.get("user_id")
        seen.add(ident)
        rows.append({**u, "was_out": False})
    for u in get_rollcall_out_users(rollcall_id):
        ident = u.get("proxy_name") or u.get("user_id")
        if ident in seen:
            continue          # can't be both; IN wins
        seen.add(ident)
        rows.append({**u, "was_out": True})
    return rows


def _not_late(chat_id: int, rollcall_id: int, **who) -> None:
    """A no-show is never also late for the same game (the nightly audit's
    rule) — clear a late mark when someone is recorded a no-show."""
    from services import late_arrivals as late_svc
    late_svc.set_late(chat_id, rollcall_id, late=False, marked_by=0, **who)


def recorded(rollcall_id: int) -> set:
    """Who is already a no-show for this game (user id int / guest name str).

    Recorded the moment the no-show penalty is charged (Telegram penalty
    panel, web settle card), before the review is closed. Marking skips
    them, forgiving never forgives them, and the review shows them ticked.
    """
    return set(get_ghost_event_identities(rollcall_id) or ())


def apply_marking(chat_id: int, rollcall_id: int, selected: set, candidate_rows: list) -> list:
    """Write ghost records for `selected` and return human-readable lines.

    `selected` holds user_id (int) for real users, proxy_name (str) for
    proxies. Rows not present in `candidate_rows` are skipped and logged —
    a selection that doesn't correspond to anyone in the session is a bug or
    a stale client, never something to write blindly.

    Does NOT finalise the session — see review_session.
    """
    # Already recorded for this game (the no-show penalty marks them as it
    # charges, on either surface): never counted twice.
    from services.identity import combined_ghost_count      # all their names, as /stats
    already = recorded(rollcall_id)
    selected = {s for s in selected if s not in already}
    user_map = {u["user_id"]: u for u in candidate_rows if u.get("user_id") is not None}
    proxy_map = {u["proxy_name"]: u for u in candidate_rows if u.get("proxy_name") is not None}
    lines = []
    for item in selected:
        if isinstance(item, int):
            u = user_map.get(item)
            if not u:
                logging.warning("Ghost: real user %s not found in candidates for rc=%s", item, rollcall_id)
                continue
            name = u.get("first_name") or u.get("username") or str(item)
            increment_ghost_count(chat_id, item, name)
            # The ghost event is what removes this game from their games
            # played and breaks their streak (both computed from history).
            add_ghost_event(rollcall_id, chat_id, item, name)
            _not_late(chat_id, rollcall_id, user_id=item)
            lines.append(f"👻 {name} — ghosted {combined_ghost_count(chat_id, user_id=item)} session(s) total")
        else:
            proxy_name = str(item)
            if proxy_name not in proxy_map:
                logging.warning("Ghost: proxy %s not found in candidates for rc=%s", proxy_name, rollcall_id)
                continue
            increment_ghost_count(chat_id, -1, proxy_name, proxy_name=proxy_name)
            add_ghost_event(rollcall_id, chat_id, None, user_name=proxy_name, proxy_name=proxy_name)
            _not_late(chat_id, rollcall_id, proxy_name=proxy_name)
            new_count = combined_ghost_count(chat_id, proxy_name=proxy_name)
            lines.append(f"👻 {proxy_name} (via /sif) — ghosted {new_count} session(s) total")
    return lines


def unmark(chat_id: int, rollcall_id: int, ident) -> bool:
    """Undo recorded() for one person — the no-show penalty was taken off
    while the game's review is still open. False when they weren't marked."""
    if ident not in recorded(rollcall_id):
        return False
    import db
    if isinstance(ident, int):
        db.delete_ghost_event(rollcall_id, user_id=ident)
        decrement_ghost_count(chat_id, ident)
    else:
        db.delete_ghost_event(rollcall_id, proxy_name=ident)
        decrement_ghost_count(chat_id, -1, proxy_name=ident)
    return True


def forgive_attendees(chat_id: int, rollcall_id: int, in_users: list, selected: set) -> int:
    """Forgive one past absence for every IN member NOT marked a no-show.

    This is the half of the review that people actually feel: answering it is
    what clears old absences for everyone who did turn up. Only IN members are
    ever forgiven — someone who dropped out was never on the hook for this
    session, so marking (or not marking) them changes nothing here.

    decrement_ghost_count floors at 0, so selected=set() means "everyone
    attended". Anyone already recorded a no-show for this game (recorded())
    is never forgiven, whatever the caller selected. Returns how many were
    forgiven.

    The absence may be on record under another name merged with this one (a
    guest who later joined and votes for themselves): their own record first,
    else that one. A person on the list under two of their names is forgiven
    once — it was one game.
    """
    selected = set(selected) | recorded(rollcall_id)
    person = _person_resolver(chat_id)
    done = set()

    def _forgive(user_id=None, proxy_name=None) -> int:
        key, uid, names = person(user_id=user_id, proxy_name=proxy_name)
        if key in done:
            return 0
        done.add(key)
        records = [(-1, n) for n in names]
        if uid is not None:
            records.insert(0 if proxy_name is None else 1, (uid, None))
        target = records[0]
        if len(records) > 1:
            target = next((r for r in records if (
                get_ghost_count_by_proxy_name(chat_id, r[1]) if r[1] is not None
                else get_ghost_count(chat_id, r[0])) > 0), target)
        if target[1] is not None:
            decrement_ghost_count(chat_id, -1, proxy_name=target[1])
        else:
            decrement_ghost_count(chat_id, target[0])
        return 1

    n = 0
    for u in in_users:
        proxy_name = u.get("proxy_name")
        real_uid = u.get("user_id")
        if proxy_name:
            if proxy_name in selected:
                continue
            n += _forgive(proxy_name=proxy_name)
        elif real_uid is not None:
            if real_uid in selected:
                continue
            n += _forgive(user_id=real_uid)
    return n


def review_session(chat_id: int, rollcall_id: int, selected: set) -> dict:
    """Record a whole review in one call: mark, forgive, close.

    Order matters and is the reason this exists as one function rather than
    three calls at each site: marking reads the pre-review counts, forgiveness
    must see the final selection, and the session is only closed once both
    have happened. Idempotent-ish by virtue of absent_marked — a session
    already reviewed won't appear in pending_reviews again.
    """
    rows = candidates(rollcall_id)
    lines = apply_marking(chat_id, rollcall_id, selected, rows)
    forgiven = forgive_attendees(chat_id, rollcall_id, get_rollcall_in_users(rollcall_id), selected)
    mark_rollcall_absent_done(rollcall_id)
    ghost_ids = recorded(rollcall_id)
    return {"ghosts": len(ghost_ids), "forgiven": forgiven, "lines": lines,
            "ghost_ids": ghost_ids}
