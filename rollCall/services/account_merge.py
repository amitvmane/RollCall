"""
Merge an email-only account into a Telegram member's account.

How the duplicate happens: an existing Telegram member signs in by email
before linking it, and gets a second, local identity (identity_space). Votes,
stats and dues made under it are a different person as far as every table is
concerned. This moves all of it onto their Telegram id, once BOTH identities
have been proven on one device (services.email_auth: the Telegram sign-in
asked for the link, the email click proved the address).

What moves, and how conflicts resolve (the person voted in the same game as
both — the answer that counts more is kept, so a game played under either
account stays a game played):

  users (votes)        re-keyed; a game answered twice keeps the stronger answer
                       (IN > waiting > MAYBE > OUT; Telegram's on a tie). On an
                       OPEN game with both accounts IN or waiting the merge is
                       refused (problems()): dropping one would free a spot
                       without the waiting list moving up
  user_stats           counters summed into the Telegram row, best streak = max
  ghost_records        ghost counts summed
  ghost_events, late_drops, push_subscriptions, identity_links,
  proxy_users, collector fields, scheduled_rollcalls, api_tokens (issuer)      re-keyed
  rollcall_teams       re-keyed (who_key u<id>), and inside saved team versions' sheets
  captains, batting    re-keyed inside the lineup JSON (the game's and saved versions')
  late_arrivals        re-keyed (who_key u<id>, user_id); the Telegram mark wins
  chat_members         re-keyed; the Telegram row wins where both exist, active if either was
  web_admins           re-keyed; the higher role wins, so no group loses an owner
  dues_entries         NEVER updated (append-only ledger): each group's balance
                       moves by a pair of compensating 'adjustment' entries
  buzz_log, join_requests, webhook_endpoints                                   re-keyed; the Telegram row wins
  login tokens         the local account's are deleted

Before anything moves, both accounts' rows are saved as JSON in
account_merges, in the same transaction — a merge can't be undone from the
app, but nothing it touched is unrecoverable.

Afterwards the local principal records merged_into_user_id, and identity
tokens already issued to the local id verify as the Telegram id
(api.identity) — so a device still signed in by email keeps working, as the
merged person, instead of quietly splitting them in two again.
"""

import json
import logging
import time
from typing import Optional

import db
from exceptions import incorrectParameter, insufficientPermissions
from identity_space import is_local_user, principal_of_local_user

_SUM_STATS = ("total_in", "total_out", "total_maybe", "total_waiting_to_in",
              "total_rollcalls", "total_response_seconds")


def _ph() -> str:
    return db.ph()


def summary(local_uid: int) -> dict:
    """What a merge would move — shown before the person confirms."""
    ph = _ph()
    with db._cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) AS n, COUNT(DISTINCT r.chat_id) AS g FROM users u "
                       f"JOIN rollcalls r ON r.id = u.rollcall_id WHERE u.user_id = {ph}", (local_uid,))
        row = cursor.fetchone()
        votes, groups = (row["n"], row["g"]) if isinstance(row, dict) else (row[0], row[1])
    return {"votes": int(votes or 0), "groups": int(groups or 0)}


def impact(local_uid: int, email: str) -> str:
    """What a merge changes, for whoever is asked to approve it."""
    n = summary(local_uid)
    games = (f"{n['votes']} game{'' if n['votes'] == 1 else 's'} in "
             f"{n['groups']} group{'' if n['groups'] == 1 else 's'}") if n["votes"] else "No games yet"
    return ("What changes:\n"
            f"• The email account's history moves to the Telegram account ({games}), "
            "with its stats, dues and admin roles. Nothing is lost.\n"
            f"• {email} will sign in as the Telegram account.\n"
            "• It can't be undone.")


def _dicts(cursor) -> list:
    """The rows of the last query as dicts, on either database."""
    names = [d[0] for d in cursor.description]
    return [dict(r) if isinstance(r, dict) else dict(zip(names, tuple(r))) for r in cursor.fetchall()]


def problems(local_uid: int, tg_uid: int) -> list:
    """What has to be sorted out before these two can be merged, in words the
    person can act on. Empty = ready."""
    ph = _ph()
    t = "TRUE" if db.db_type == "postgresql" else "1"
    with db._cursor() as cursor:
        cursor.execute(
            f"SELECT r.title AS title, c.group_name AS group_name FROM users a "
            f"JOIN users b ON b.rollcall_id = a.rollcall_id AND b.user_id = {ph} "
            f"JOIN rollcalls r ON r.id = a.rollcall_id LEFT JOIN chats c ON c.chat_id = r.chat_id "
            f"WHERE a.user_id = {ph} AND r.is_active = {t} "
            f"AND a.status IN ('in', 'waitlist') AND b.status IN ('in', 'waitlist') ORDER BY r.id",
            (tg_uid, local_uid))
        return [f"You're on '{r['title']}' in {r['group_name'] or 'a group'} with both accounts. "
                f"Vote OUT with one of them first." for r in _dicts(cursor)]


# Every table a merge changes, and the column naming the person. Left out of
# the saved copy: device push keys and sign-in tokens (secrets, not history).
_SNAPSHOT = (("users", "user_id"), ("user_stats", "user_id"), ("ghost_records", "user_id"),
             ("ghost_events", "user_id"), ("late_drops", "user_id"), ("late_arrivals", "user_id"),
             ("chat_members", "user_id"), ("web_admins", "tg_user_id"), ("dues_entries", "user_id"),
             ("identity_links", "canonical_user_id"), ("proxy_users", "proxy_owner_id"),
             ("join_requests", "user_id"), ("buzz_log", "user_id"))


def _save_snapshot(cursor, L: int, T: int) -> None:
    ph = _ph()
    data = {}
    for who, uid in (("from", L), ("into", T)):
        rows = {}
        for table, col in _SNAPSHOT:
            cursor.execute(f"SELECT * FROM {table} WHERE {col} = {ph}", (uid,))
            rows[table] = _dicts(cursor)
        cursor.execute(f"SELECT * FROM rollcall_teams WHERE who_key = {ph}", (f"u{uid}",))
        rows["rollcall_teams"] = _dicts(cursor)
        data[who] = {k: v for k, v in rows.items() if v}
    cursor.execute(f"INSERT INTO account_merges (from_user_id, into_user_id, merged_at, snapshot) "
                   f"VALUES ({ph},{ph},{ph},{ph})", (L, T, int(time.time()), json.dumps(data, default=str)))


_RANK = {"in": 3, "waitlist": 2, "maybe": 1}


def _merge_votes(cursor, L: int, T: int) -> None:
    """One row per (rollcall, person): where both answered, the stronger
    answer stays. The kept row carries the Telegram name either way."""
    ph = _ph()
    ex = cursor.execute
    ex(f"SELECT a.id AS lid, a.status AS ls, b.id AS tid, b.status AS ts, "
       f"b.first_name AS fn, b.username AS un FROM users a "
       f"JOIN users b ON b.rollcall_id = a.rollcall_id AND b.user_id = {ph} WHERE a.user_id = {ph}", (T, L))
    for r in _dicts(cursor):
        if _RANK.get(r["ls"], 0) > _RANK.get(r["ts"], 0):
            ex(f"DELETE FROM users WHERE id = {ph}", (r["tid"],))
            ex(f"UPDATE users SET first_name = {ph}, username = {ph} WHERE id = {ph}", (r["fn"], r["un"], r["lid"]))
        else:
            ex(f"DELETE FROM users WHERE id = {ph}", (r["lid"],))
    ex(f"UPDATE users SET user_id = {ph} WHERE user_id = {ph}", (T, L))


def affected_chats(local_uid: int) -> list:
    ph = _ph()
    chats = set()
    with db._cursor() as cursor:
        for sql in (f"SELECT DISTINCT r.chat_id FROM users u JOIN rollcalls r ON r.id = u.rollcall_id "
                    f"WHERE u.user_id = {ph}",
                    f"SELECT DISTINCT chat_id FROM chat_members WHERE user_id = {ph}",
                    f"SELECT DISTINCT chat_id FROM user_stats WHERE user_id = {ph}",
                    f"SELECT DISTINCT chat_id FROM web_admins WHERE tg_user_id = {ph}",
                    f"SELECT DISTINCT chat_id FROM dues_entries WHERE user_id = {ph}"):
            cursor.execute(sql, (local_uid,))
            for r in cursor.fetchall():
                chats.add(int(r["chat_id"] if isinstance(r, dict) else r[0]))
    return sorted(chats)


def _merge_rows(cursor, L: int, T: int) -> None:
    """Everything except the ledger, in the caller's transaction."""
    ph = _ph()
    ex = cursor.execute

    _merge_votes(cursor, L, T)

    # Counters: summed where both exist.
    cols = ", ".join(("chat_id", "best_streak") + _SUM_STATS)
    ex(f"SELECT {cols} FROM user_stats WHERE user_id = {ph}", (L,))
    for r in cursor.fetchall():
        r = dict(r) if isinstance(r, dict) else dict(zip(cols.split(", "), r))
        ex(f"SELECT 1 FROM user_stats WHERE chat_id = {ph} AND user_id = {ph}", (r["chat_id"], T))
        if cursor.fetchone():
            sets = ", ".join(f"{c} = COALESCE({c}, 0) + {ph}" for c in _SUM_STATS)
            ex(f"UPDATE user_stats SET {sets}, best_streak = CASE WHEN COALESCE(best_streak, 0) < {ph} "
               f"THEN {ph} ELSE best_streak END WHERE chat_id = {ph} AND user_id = {ph}",
               tuple(int(r[c] or 0) for c in _SUM_STATS)
               + (int(r["best_streak"] or 0), int(r["best_streak"] or 0), r["chat_id"], T))
            ex(f"DELETE FROM user_stats WHERE chat_id = {ph} AND user_id = {ph}", (r["chat_id"], L))
        else:
            ex(f"UPDATE user_stats SET user_id = {ph} WHERE chat_id = {ph} AND user_id = {ph}",
               (T, r["chat_id"], L))

    ex(f"SELECT chat_id, ghost_count FROM ghost_records WHERE user_id = {ph}", (L,))
    for r in cursor.fetchall():
        cid, n = (r["chat_id"], r["ghost_count"]) if isinstance(r, dict) else (r[0], r[1])
        ex(f"SELECT 1 FROM ghost_records WHERE chat_id = {ph} AND user_id = {ph}", (cid, T))
        if cursor.fetchone():
            ex(f"UPDATE ghost_records SET ghost_count = COALESCE(ghost_count, 0) + {ph} "
               f"WHERE chat_id = {ph} AND user_id = {ph}", (int(n or 0), cid, T))
            ex(f"DELETE FROM ghost_records WHERE chat_id = {ph} AND user_id = {ph}", (cid, L))
        else:
            ex(f"UPDATE ghost_records SET user_id = {ph} WHERE chat_id = {ph} AND user_id = {ph}", (T, cid, L))

    # Still a member if either account is: the Telegram row that is kept may
    # be one that left the group.
    t = "TRUE" if db.db_type == "postgresql" else "1"
    ex(f"UPDATE chat_members SET is_active = {t} WHERE user_id = {ph} AND chat_id IN "
       f"(SELECT chat_id FROM (SELECT chat_id FROM chat_members WHERE user_id = {ph} AND is_active = {t}) t)",
       (T, L))

    # One row per (rollcall, person) / (chat, person): the Telegram row wins.
    for table, scope in (("late_drops", "rollcall_id"), ("chat_members", "chat_id"),
                         ("buzz_log", "rollcall_id"), ("join_requests", "chat_id")):
        ex(f"DELETE FROM {table} WHERE user_id = {ph} AND {scope} IN "
           f"(SELECT {scope} FROM (SELECT {scope} FROM {table} WHERE user_id = {ph}) t)", (L, T))
        ex(f"UPDATE {table} SET user_id = {ph} WHERE user_id = {ph}", (T, L))
    ex(f"DELETE FROM rollcall_teams WHERE who_key = {ph} AND rollcall_id IN "
       f"(SELECT rollcall_id FROM (SELECT rollcall_id FROM rollcall_teams WHERE who_key = {ph}) t)",
       (f"u{L}", f"u{T}"))
    ex(f"UPDATE rollcall_teams SET who_key = {ph} WHERE who_key = {ph}", (f"u{T}", f"u{L}"))
    # Late arrivals: one mark per (game, person) — the Telegram one wins.
    ex(f"DELETE FROM late_arrivals WHERE who_key = {ph} AND rollcall_id IN "
       f"(SELECT rollcall_id FROM (SELECT rollcall_id FROM late_arrivals WHERE who_key = {ph}) t)",
       (f"u{L}", f"u{T}"))
    ex(f"UPDATE late_arrivals SET who_key = {ph}, user_id = {ph} WHERE who_key = {ph}",
       (f"u{T}", T, f"u{L}"))
    # Saved (published) team versions hold the same key inside their JSON
    # sheet — the quoted token is exact, so another id can't match.
    ex(f"UPDATE rollcall_team_versions SET sheet = REPLACE(sheet, {ph}, {ph}) WHERE sheet LIKE {ph}",
       (f'"u{L}"', f'"u{T}"', f'%"u{L}"%'))
    # So do captains and the batting order, on the game and in saved versions.
    for table in ("rollcalls", "rollcall_team_versions"):
        ex(f"UPDATE {table} SET lineup = REPLACE(lineup, {ph}, {ph}) WHERE lineup LIKE {ph}",
           (f'"u{L}"', f'"u{T}"', f'%"u{L}"%'))

    # Admin grants: the higher role survives, so an owner stays an owner.
    ex(f"SELECT chat_id, role FROM web_admins WHERE tg_user_id = {ph}", (L,))
    for r in cursor.fetchall():
        cid, role = (r["chat_id"], r["role"]) if isinstance(r, dict) else (r[0], r[1])
        ex(f"SELECT role FROM web_admins WHERE chat_id = {ph} AND tg_user_id = {ph}", (cid, T))
        mine = cursor.fetchone()
        if mine:
            if role == "owner":
                ex(f"UPDATE web_admins SET role = 'owner' WHERE chat_id = {ph} AND tg_user_id = {ph}", (cid, T))
            ex(f"DELETE FROM web_admins WHERE chat_id = {ph} AND tg_user_id = {ph}", (cid, L))
        else:
            ex(f"UPDATE web_admins SET tg_user_id = {ph} WHERE chat_id = {ph} AND tg_user_id = {ph}", (T, cid, L))

    for table, col in (("ghost_events", "user_id"), ("push_subscriptions", "tg_user_id"),
                       ("identity_links", "canonical_user_id"), ("proxy_users", "proxy_owner_id"),
                       ("rollcalls", "collector_uid"), ("game_closures", "collector_uid"),
                       ("chats", "last_collector_uid"), ("scheduled_rollcalls", "created_by_uid"),
                       # App keys answer to their issuer's admin standing,
                       # which has just moved to the Telegram id.
                       ("api_tokens", "issued_by_user_id"), ("webhook_endpoints", "created_by")):
        ex(f"UPDATE {table} SET {col} = {ph} WHERE {col} = {ph}", (T, L))
    # Already in the group: nothing left to ask for.
    ex(f"DELETE FROM join_requests WHERE user_id = {ph} AND chat_id IN "
       f"(SELECT chat_id FROM chat_members WHERE user_id = {ph} AND is_active = {t})", (T, T))
    ex(f"DELETE FROM member_login_tokens WHERE user_id = {ph}", (L,))
    ex(f"DELETE FROM web_direct_login_tokens WHERE tg_user_id = {ph}", (L,))


def _move_dues(L: int, T: int, actor_name: str) -> int:
    """Move each group's balance with compensating entries (append-only)."""
    ph = _ph()
    with db._cursor() as cursor:
        cursor.execute(f"SELECT chat_id AS c, COALESCE(SUM({db._AMOUNT}), 0) AS b, MAX(member_name) AS n "
                       f"FROM dues_entries WHERE user_id = {ph} GROUP BY chat_id", (L,))
        balances = [(int(r["c"]), int(r["b"]), r["n"]) if isinstance(r, dict) else (int(r[0]), int(r[1]), r[2])
                    for r in cursor.fetchall()]
    moved = 0
    for cid, balance, name in balances:
        if not balance:
            continue
        target_name = db._member_display_name(cid, T)
        db.add_dues_entry(cid, None, L, name or "email account", "adjustment", -balance,
                          f"Account merged into {target_name}", T, actor_name)
        db.add_dues_entry(cid, None, T, target_name, "adjustment", balance,
                          f"Balance from merged email account ({name})", T, actor_name)
        db.log_admin_action(cid, T, actor_name, "account_merge_dues",
                            target_name=target_name, details=f"{balance}")
        moved += 1
    return moved


def resolve_merged(user_id: int) -> int:
    """Follow merges to the account a user id now is (a few hops at most:
    an account can be merged into one that is later merged too)."""
    seen = 0
    while seen < 5:
        nxt = merged_into(user_id)
        if not nxt:
            return user_id
        user_id, seen = nxt, seen + 1
    return user_id


def merged_into(local_uid: int) -> Optional[int]:
    """The account a merged local account was merged into, if any."""
    if not is_local_user(local_uid):
        return None
    try:
        with db._cursor() as cursor:
            cursor.execute(f"SELECT merged_into_user_id FROM principals WHERE id = {_ph()}",
                           (principal_of_local_user(local_uid),))
            row = cursor.fetchone()
            if row is None:
                return None
            v = row["merged_into_user_id"] if isinstance(row, dict) else row[0]
            return int(v) if v else None
    except Exception:
        logging.exception("account_merge.merged_into failed")
        return None


async def merge(local_uid: int, tg_uid: int, actor_name: str, email: Optional[str] = None) -> dict:
    """Move everything from local_uid onto tg_uid. Caller has proven both.
    `email`: the local account's sign-in address, moved in the same
    transaction — or a failure between the two would leave an address that
    signs in to nobody, and starts a third account next time."""
    if not is_local_user(local_uid):
        raise incorrectParameter("Only an email-only account can be merged.")
    if tg_uid <= 0 or tg_uid == local_uid:
        raise incorrectParameter("Pick a different account to merge into.")
    if merged_into(local_uid):
        raise incorrectParameter("That account has already been merged.")
    from rollcall_manager import manager
    chats = affected_chats(local_uid)
    # Sorted order, one pass: every other path takes one chat lock at a time,
    # so this can't deadlock against them.
    held, locked = [], set()
    try:
        # Re-check after locking: a vote in a NEW group between listing the
        # chats and taking the locks would leave that group's open rollcall
        # holding the old id in memory. Lock it too, until nothing changes.
        while True:
            for c in sorted(set(chats) - locked):
                lock = manager.get_chat_write_lock(c)
                await lock.acquire()
                held.append(lock)
                locked.add(c)
            again = affected_chats(local_uid)
            if set(again) <= locked:
                break
            chats = sorted(set(chats) | set(again))
        # Checked under the locks: a vote can't slip in between.
        blocked = problems(local_uid, tg_uid)
        if blocked:
            raise incorrectParameter(" ".join(blocked))
        # All or nothing: once merged_into is set a merge can't be run again,
        # so dues left behind by a failure here would be stuck for good.
        from services import guest_ids
        with db.transaction():
            with db._cursor(commit=True) as cursor:
                _save_snapshot(cursor, local_uid, tg_uid)
                _merge_rows(cursor, local_uid, tg_uid)
                cursor.execute(f"UPDATE principals SET merged_into_user_id = {_ph()} WHERE id = {_ph()}",
                               (tg_uid, principal_of_local_user(local_uid)))
            dues_groups = _move_dues(local_uid, tg_uid, actor_name)
            if email:
                from services import principals
                principals.unlink(principals.EMAIL, email)
                if not principals.link(principals.for_telegram(tg_uid), principals.EMAIL, email):
                    raise RuntimeError("account_merge: couldn't move the email sign-in")
            for cid in chats:               # guests merged into the old id
                guest_ids.follow(cid)
        # Open rollcalls hold their voters in memory: reload from the rows
        # just re-keyed, inside the same locks.
        for cid in chats:
            for rc in manager.get_rollcalls(cid):
                rc._load_users_from_db()
    finally:
        for lock in reversed(held):
            lock.release()
    for cid in chats:
        db.log_admin_action(cid, tg_uid, actor_name, "account_merge", target_name=str(local_uid))
    logging.info("[account_merge] %s -> %s chats=%s dues_groups=%s", local_uid, tg_uid, chats, dues_groups)
    return {"groups": len(chats), "dues_groups": dues_groups}


async def merge_in_group(chat_id: int, from_uid: int, into_uid: int, *, actor_user_id: int,
                         actor_name: str) -> dict:
    """An OWNER merges two people in their group. Only an email-only account
    whose whole history is in THIS group: a merge is global, and an owner of
    one group must not be able to rewrite someone's record in another."""
    if db.get_web_admin_role(chat_id, actor_user_id) != "owner":
        raise insufficientPermissions("Only a group owner can merge two accounts.")
    if not is_local_user(from_uid):
        raise incorrectParameter(
            "Only an account without Telegram can be merged here. A Telegram member's "
            "account is theirs to merge (account menu → Email sign-in).")
    if db.get_member_display_info(chat_id, into_uid) is None:
        raise incorrectParameter("Merge into a member of this group.")
    elsewhere = [c for c in affected_chats(from_uid) if c != chat_id]
    if elsewhere:
        raise insufficientPermissions(
            "That account is also in other groups, so only its owner can merge it — "
            "they sign in with Telegram and add their email.")
    return await merge(from_uid, into_uid, actor_name)
