"""Permanent guest ids — written with every guest entry; games are counted by them.

A guest (/sif) is stored by name everywhere, so a name that changes hands, is
renamed or is just "+1" can put one person's games and money on another. Here
each guest gets an id in tables of their own; no existing row is touched (the
money ledger can't be):

    guests       one row per guest; `name` is only the label. Merged by an
                 admin: member_user_id, or merged_into_guest_id
    guest_names  what a name means in this group today
    guest_games  who a name was on one game

A known name is the guest it already was; a new name gets a new id; a stand-in
("+1") gets one of its own on every game, which stays with the person when an
admin says who it was. An id is never used again for someone else.

    seen / unseen / refiled   one entry, inside the write that makes it (db.py)
    follow                    after a rename, split or merge: `build`, in the
                              same transaction
    build                     works the whole group out from what is on record;
                              run at every start, so nothing stays missing

Both ways must agree: after any change `build` has nothing left to write
(integration_tests/test_guest_ids.py). A failure here is logged and undone
alone, it never costs the vote or the payment it came with.

`who` answers "whose entry is this?" for the screens. Moved to it so far: games
(stats card, leaderboard, streaks, reviews), no-shows, late marks and money (the
ledger's rows keep the name they were written under; only whose they are is
asked here). An entry without an id is read by its name, as before.

`compare` counts every number twice more, once through the ids and once through
the names, in code no screen uses, and lists each one where the two and what
the group sees don't agree (nightly audit, scripts/guest_ids_check.py). All
"+1" games are still shown as one guest, so the ids are added up the same way.
`unclear` lists what only the owner can answer. Nothing here is guessed.
"""
from __future__ import annotations

import functools
import logging
import time
from collections import Counter

import db


def _key(name) -> str:
    return (name or "").casefold()


def _rows(sql: str, *args) -> list[dict]:
    with db._cursor() as cur:
        cur.execute(sql, args)
        return [dict(r) for r in cur.fetchall()]


def _names(chat_id: int) -> dict:
    """{name key: Counter of its spellings} from every table that has one."""
    p, out = db.ph(), {}
    for sql in (
            f"SELECT pu.name AS n FROM proxy_users pu JOIN rollcalls r ON r.id = pu.rollcall_id WHERE r.chat_id = {p}",
            f"SELECT proxy_name AS n FROM ghost_records WHERE chat_id = {p} AND proxy_name IS NOT NULL",
            f"SELECT proxy_name AS n FROM ghost_events WHERE chat_id = {p} AND proxy_name IS NOT NULL",
            f"SELECT proxy_name AS n FROM late_arrivals WHERE chat_id = {p} AND proxy_name IS NOT NULL",
            f"SELECT member_name AS n FROM dues_entries WHERE chat_id = {p} AND user_id IS NULL"):
        for r in _rows(sql, chat_id):
            if _key(r["n"]):
                out.setdefault(_key(r["n"]), Counter())[r["n"]] += 1
    return out


def _people(chat_id: int) -> list[dict]:
    """Today's guests: [{keys, lead, label, said, user_id | into (a lead key)}]."""
    names = _names(chat_id)
    links = {}
    for ln in db.list_identity_links(chat_id, status="linked"):
        alias, to = ln["alias_proxy_name"], ln["canonical_proxy_name"]
        names.setdefault(_key(alias), Counter())[alias] += 0
        if to is not None:
            names.setdefault(_key(to), Counter())[to] += 0
        if ln["canonical_user_id"] is not None or _key(to) != _key(alias):
            links[_key(alias)] = ln
    leading = {_key(ln["canonical_proxy_name"]): ln["canonical_proxy_name"]
               for ln in db.list_identity_links(chat_id, status="linked") if ln["canonical_proxy_name"]}

    def lead(k):
        seen = set()
        while k in links and links[k].get("renamed") and links[k]["canonical_user_id"] is None and k not in seen:
            seen.add(k)
            k = _key(links[k]["canonical_proxy_name"])
        return k

    people: dict = {}
    for k in sorted(names):
        people.setdefault(lead(k), []).append(k)
    out = []
    for k, keys in people.items():
        ln = links.get(k) or {}
        out.append({
            "lead": k, "keys": keys,
            "label": leading.get(k) or max(sorted(names[k]), key=lambda n: names[k][n]),
            "said": k in leading,                       # an admin chose this spelling
            "user_id": ln.get("canonical_user_id"),
            "into": lead(_key(ln["canonical_proxy_name"])) if ln.get("canonical_proxy_name") else None})
    return out


def _new_guest(cur, chat_id: int, name: str, into: int | None = None) -> int:
    p = db.ph()
    sql = f"INSERT INTO guests (chat_id, name, merged_into_guest_id) VALUES ({p}, {p}, {p})"
    if db.db_type == "postgresql":
        cur.execute(sql + " RETURNING id", (chat_id, name, into))
        return cur.fetchone()[0]
    cur.execute(sql, (chat_id, name, into))
    return cur.lastrowid


# ── One entry, as it is written ────────────────────────────────────────────

def _one(cur, sql: str, *args):
    cur.execute(sql, args)
    row = cur.fetchone()
    return tuple(row) if row else None


def seen(cur, chat_id: int | None, name, rollcall_id: int | None = None) -> None:
    """A guest's name was written: on this rollcall's list, or (no rollcall)
    on a payment, a no-show or a late mark."""
    from services.rename import is_stand_in
    key, p = _key(name), db.ph()
    if not key:
        return
    if rollcall_id is not None:
        if _one(cur, f"SELECT 1 FROM guest_games WHERE rollcall_id = {p} AND name_key = {p}", rollcall_id, key):
            return
        chat_id = _one(cur, f"SELECT chat_id FROM rollcalls WHERE id = {p}", rollcall_id)[0]
    row = _one(cur, f"SELECT guest_id FROM guest_names WHERE chat_id = {p} AND name_key = {p}", chat_id, key)
    gid = row[0] if row else _new_guest(cur, chat_id, name)
    if not row:
        cur.execute(f"INSERT INTO guest_names (chat_id, name_key, guest_id) VALUES ({p}, {p}, {p})",
                    (chat_id, key, gid))
    if rollcall_id is None:
        return
    if is_stand_in(name):
        # Whoever came along that day. If an admin said who "+1" is, that holds.
        said = _one(cur, f"SELECT 1 FROM guests WHERE id = {p} AND (member_user_id IS NOT NULL "
                         f"OR merged_into_guest_id IS NOT NULL)", gid) or _one(
            cur, f"SELECT 1 FROM guest_names WHERE chat_id = {p} AND guest_id = {p} AND name_key <> {p}",
            chat_id, gid, key)
        gid = _new_guest(cur, chat_id, name, gid if said else None)
    cur.execute(f"INSERT INTO guest_games (rollcall_id, name_key, guest_id) VALUES ({p}, {p}, {p})",
                (rollcall_id, key, gid))


def unseen(cur, rollcall_id: int, name) -> None:
    """Taken off a list. The guest keeps the id; a removed "+1"'s is spent."""
    p = db.ph()
    cur.execute(f"SELECT name FROM proxy_users WHERE rollcall_id = {p}", (rollcall_id,))
    if _key(name) not in {_key(r[0]) for r in cur.fetchall()}:       # old lists can hold two spellings
        cur.execute(f"DELETE FROM guest_games WHERE rollcall_id = {p} AND name_key = {p}", (rollcall_id, _key(name)))


def refiled(cur, rollcall_id: int, old: str, new: str) -> None:
    """One game's entry got another name. A "+1" who turns out to be someone
    takes the id along: it becomes theirs, or points at the one they have.
    Anyone else's is worked out by the `follow` that ends every rename."""
    from services.rename import is_stand_in
    p, old_key, new_key = db.ph(), _key(old), _key(new)
    row = _one(cur, f"SELECT g.guest_id, r.chat_id FROM guest_games g JOIN rollcalls r ON r.id = g.rollcall_id "
                    f"WHERE g.rollcall_id = {p} AND g.name_key = {p}", rollcall_id, old_key)
    if row is None or old_key == new_key:
        return
    gid, chat_id = row
    if is_stand_in(old) and not is_stand_in(new):
        theirs = _one(cur, f"SELECT guest_id FROM guest_names WHERE chat_id = {p} AND name_key = {p}", chat_id, new_key)
        if theirs is None:
            cur.execute(f"UPDATE guests SET name = {p}, merged_into_guest_id = NULL WHERE id = {p}", (new, gid))
            cur.execute(f"INSERT INTO guest_names (chat_id, name_key, guest_id) VALUES ({p}, {p}, {p})",
                        (chat_id, new_key, gid))
        elif theirs[0] != gid:
            cur.execute(f"UPDATE guests SET merged_into_guest_id = {p} WHERE id = {p}", (theirs[0], gid))
            gid = theirs[0]
    cur.execute(f"DELETE FROM guest_games WHERE rollcall_id = {p} AND name_key IN ({p}, {p})",
                (rollcall_id, old_key, new_key))
    cur.execute(f"INSERT INTO guest_games (rollcall_id, name_key, guest_id) VALUES ({p}, {p}, {p})",
                (rollcall_id, new_key, gid))


def safely(cur, fn, *args) -> None:
    """Run one step on the caller's open cursor; if it fails, undo it alone."""
    cur.execute("SAVEPOINT guest_ids")
    try:
        fn(*args)
    except Exception:
        logging.exception("guest ids: %s failed; the next start files it", getattr(fn, "__name__", fn))
        cur.execute("ROLLBACK TO SAVEPOINT guest_ids")
    cur.execute("RELEASE SAVEPOINT guest_ids")


def follow(chat_id: int) -> None:
    """The group's names changed meaning (renamed, split, merged). Call it last
    in the same transaction: half-way through, a rename looks like two people."""
    with db.transaction(), db._cursor(commit=True) as cur:
        safely(cur, build, chat_id)


def followed(fn):
    """For a function (chat_id, …) that changes who a name is."""
    @functools.wraps(fn)
    def wrapper(chat_id, *args, **kwargs):
        with db.transaction():
            result = fn(chat_id, *args, **kwargs)
            follow(chat_id)
            return result
    return wrapper


def build_all() -> int:
    """Every group, at start-up: the entries from before the ids existed, and
    any a failure left out. Returns how many groups could not be filed."""
    failed = 0
    for chat_id in db.get_all_chat_ids():
        try:
            build(chat_id)
        except Exception:
            failed += 1
            logging.exception("guest ids: chat %s not filed", chat_id)
    return failed


# ── The whole group, from what is on record ────────────────────────────────

def build(chat_id: int) -> int:
    """File this group's guests under ids; returns how many there are.
    Safe to run again: it writes only what changed since."""
    from services.rename import is_stand_in
    p = db.ph()
    with db.transaction():
        people = _people(chat_id)
        have = {r["name_key"]: r["guest_id"] for r in _rows(
            f"SELECT name_key, guest_id FROM guest_names WHERE chat_id = {p}", chat_id)}
        guests = {r["id"]: r for r in _rows(
            f"SELECT id, name, member_user_id, merged_into_guest_id FROM guests WHERE chat_id = {p}", chat_id)}
        # Who keeps an id two people now claim (a rename taken back, a split):
        # the one it is labelled as.
        ids, taken = {}, set()
        for labelled in (True, False):
            for who in people:
                if who["lead"] in ids:
                    continue
                for k in [who["lead"], *who["keys"]]:
                    gid = have.get(k)
                    if gid in guests and gid not in taken and (
                            not labelled or _key(guests[gid]["name"]) in who["keys"]):
                        ids[who["lead"]] = gid
                        taken.add(gid)
                        break
        with db._cursor(commit=True) as cur:
            for who in people:
                if who["lead"] not in ids:
                    ids[who["lead"]] = _new_guest(cur, chat_id, who["label"])
                elif not who["said"] and _key(guests[ids[who["lead"]]]["name"]) == who["lead"]:
                    who["label"] = guests[ids[who["lead"]]]["name"]      # a label stays as it was
            want = {k: ids[who["lead"]] for who in people for k in who["keys"]}
            state = {ids[who["lead"]]: (who["label"], who["user_id"], ids.get(who["into"])) for who in people}
            for k, gid in have.items():
                if gid in state or gid not in guests:
                    continue
                if k in want:           # two ids that turned out to be one person: the spare points at theirs
                    state[gid] = (guests[gid]["name"], None, want[k])
                elif _key(guests[gid]["name"]) == k:     # on no list now; typed again, it is the same guest
                    want[k] = gid
                    state[gid] = (guests[gid]["name"], None, None)
            _sync(cur, "guest_names", "chat_id", have, want, lambda k: (chat_id, k))

            games = {(r["rollcall_id"], r["name_key"]): r["guest_id"] for r in _rows(
                f"SELECT g.rollcall_id, g.name_key, g.guest_id FROM guest_games g "
                f"JOIN rollcalls r ON r.id = g.rollcall_id WHERE r.chat_id = {p}", chat_id)}
            on = {}
            for r in _rows(f"SELECT pu.rollcall_id, pu.name FROM proxy_users pu JOIN rollcalls r "
                           f"ON r.id = pu.rollcall_id WHERE r.chat_id = {p} ORDER BY pu.id", chat_id):
                on.setdefault((r["rollcall_id"], _key(r["name"])), r["name"])
            said = {k for who in people for k in who["keys"]
                    if who["user_id"] is not None or who["into"] or len(who["keys"]) > 1}
            filed, own = {}, set(want.values())
            for (rc, k), name in on.items():
                if k not in want:
                    continue
                if not is_stand_in(name):
                    filed[rc, k] = want[k]
                    continue
                gid, into = games.get((rc, k)), want[k] if k in said else None
                if gid in guests and gid not in own and _key(guests[gid]["name"]) == k:
                    state[gid] = (guests[gid]["name"], None, into)
                else:
                    gid = _new_guest(cur, chat_id, name, into)
                own.add(gid)
                filed[rc, k] = gid
            _sync(cur, "guest_games", "rollcall_id", games, filed, lambda k: k)
            for gid, now in state.items():
                g = guests.get(gid)
                if (g["name"], g["member_user_id"], g["merged_into_guest_id"]) != now if g else now[1:] != (None, None):
                    cur.execute(f"UPDATE guests SET name = {p}, member_user_id = {p}, merged_into_guest_id = {p} "
                                f"WHERE id = {p}", (*now, gid))
    return len(people)


def _sync(cur, table: str, col: str, have: dict, want: dict, pk) -> None:
    p = db.ph()
    where = f"WHERE {col} = {p} AND name_key = {p}"
    for k in have.keys() - want.keys():
        cur.execute(f"DELETE FROM {table} {where}", pk(k))
    for k, gid in want.items():
        if k not in have:
            cur.execute(f"INSERT INTO {table} ({col}, name_key, guest_id) VALUES ({p}, {p}, {p})", (*pk(k), gid))
        elif have[k] != gid:
            cur.execute(f"UPDATE {table} SET guest_id = {p} {where}", (gid, *pk(k)))


# ── Whose entry is this? (the screens) ─────────────────────────────────────

class Who:
    """One group's guest entries → the people they are. Built once, then every
    answer is from memory."""

    def __init__(self, chat_id: int):
        from services import identity
        from services.rename import is_stand_in
        p = db.ph()
        self._guests = {g["id"]: g for g in _rows(f"SELECT * FROM guests WHERE chat_id = {p}", chat_id)}
        self._names = {r["name_key"]: r["guest_id"] for r in _rows(
            f"SELECT name_key, guest_id FROM guest_names WHERE chat_id = {p}", chat_id)}
        # Every "+1" is still shown as one guest: its games go by the name.
        self._games = {(r["rollcall_id"], r["name_key"]): r["guest_id"] for r in _rows(
            f"SELECT g.* FROM guest_games g JOIN rollcalls r ON r.id = g.rollcall_id WHERE r.chat_id = {p}", chat_id)
            if not is_stand_in(r["name_key"])}
        self._links = identity.get_canonical_map(chat_id)

    def _guest(self, rollcall_id, name):
        gid = self._games.get((rollcall_id, _key(name))) or self._names.get(_key(name))
        return gid if gid in self._guests else None

    def person(self, rollcall_id, name) -> dict:
        """{"kind": "user"|"proxy", "user_id", "proxy_name"}, merges followed —
        the shape of services.identity.resolve_canonical."""
        gid, been = self._guest(rollcall_id, name), set()
        while gid in self._guests and gid not in been:
            been.add(gid)
            g = self._guests[gid]
            if g["member_user_id"] is not None:
                return {"kind": "user", "user_id": int(g["member_user_id"]), "proxy_name": None}
            if g["merged_into_guest_id"] is None:
                return {"kind": "proxy", "user_id": None, "proxy_name": g["name"]}
            gid = g["merged_into_guest_id"]
        return self._links.get((name or "").lower()) or {"kind": "proxy", "user_id": None, "proxy_name": name}

    def linked(self, name) -> bool:
        """Was this name merged or renamed into another?"""
        return (name or "").lower() in self._links

    def knows(self, name) -> bool:
        return _key(name) in self._names

    def names(self, person: dict) -> list:
        """Every guest name that is this person today (as keys)."""
        return sorted(k for k in self._names if same(self.person(None, k), person))

    def one_of(self, names):
        """fn(rollcall_id, name): is this entry one of these people's? A name
        stands for its person: every other name they have counts too."""
        def key(person):
            return person["kind"], person["user_id"], _key(person["proxy_name"])
        people = {key(self.person(None, n)) for n in names}
        return lambda rollcall_id, name: key(self.person(rollcall_id, name)) in people


def same(a: dict, b: dict) -> bool:
    """Two answers of `person`: is it one and the same?"""
    return (a["kind"], a["user_id"], _key(a["proxy_name"])) == (b["kind"], b["user_id"], _key(b["proxy_name"]))


def nobody(person: dict) -> bool:
    """A "+1" nobody put a name to: someone else each game, so not a person to
    rank, congratulate or show a card for. Their games still count in the
    group's totals. (One an admin merged into somebody is that somebody.)"""
    from services.rename import is_stand_in
    return person["kind"] == "proxy" and is_stand_in(person["proxy_name"])


NOBODY = ("'{name}' isn't one person: it's a different guest each game, so there's no card for it.\n\n"
          "Know who one of them was? On the web page: Admin → Rename people.")


_who_cache: dict = {}
_CACHE_SECONDS = 20          # a write by another process (a restore) moves no write_seq


def who(chat_id: int) -> Who:
    """The group's Who, kept until the next write."""
    if db.in_transaction():
        return Who(chat_id)                          # may see rows that are never committed
    seq, now = db.write_seq(), time.monotonic()
    hit = _who_cache.get(chat_id)
    if not hit or hit[0] != seq or now - hit[1] >= _CACHE_SECONDS:
        if len(_who_cache) >= 200:
            _who_cache.clear()
        hit = _who_cache[chat_id] = (seq, now, Who(chat_id))
    return hit[2]


# ── The same numbers, counted again: through the ids, and through the names ─

_RANK = {"in": 4, "waitlist": 3, "maybe": 2, "out": 1}


def _by_id(chat_id: int) -> tuple[dict, dict]:
    """({person: numbers}, {person: label}); a person is ("member", user id)
    or ("guest", guest id). Reads names only to look up their id. Shares no
    code with `Who`: it is what checks it."""
    from services.rename import is_stand_in
    p = db.ph()
    guests = {g["id"]: g for g in _rows(f"SELECT * FROM guests WHERE chat_id = {p}", chat_id)}
    names = {r["name_key"]: r["guest_id"] for r in _rows(
        f"SELECT name_key, guest_id FROM guest_names WHERE chat_id = {p}", chat_id)}
    on_game = {(r["rollcall_id"], r["name_key"]): r["guest_id"] for r in _rows(
        f"SELECT g.* FROM guest_games g JOIN rollcalls r ON r.id = g.rollcall_id WHERE r.chat_id = {p}", chat_id)}

    def person(user_id, name, game=None):
        if user_id is not None and user_id != -1:           # -1: a guest's no-show row
            return "member", int(user_id)
        gid = on_game.get((game, _key(name))) or names.get(_key(name))
        g = guests.get(gid)
        if g and g["merged_into_guest_id"] is None and g["member_user_id"] is None and is_stand_in(g["name"]):
            gid = names.get(_key(g["name"]))     # every "+1" is one guest on today's screens
        for _ in range(len(guests) + 1):
            g = guests.get(gid)
            if g is None:
                return "guest", f"no id: {name}"
            if g["member_user_id"] is not None:
                return "member", int(g["member_user_id"])
            if g["merged_into_guest_id"] is None:
                return "guest", gid
            gid = g["merged_into_guest_id"]
        return "guest", f"goes round in circles: {name}"

    out = _count(chat_id, person)
    return out, {w: guests[w[1]]["name"] if w[0] == "guest" and w[1] in guests else str(w[1]) for w in out}


def _by_name(chat_id: int) -> dict:
    """{person: numbers} with nothing but names and the admins' merges; a guest
    is ("guest", the key of the name they go by)."""
    links = {_key(ln["alias_proxy_name"]): ln for ln in db.list_identity_links(chat_id, status="linked")}

    def person(user_id, name, game=None):
        if user_id is not None and user_id != -1:
            return "member", int(user_id)
        k, been = _key(name), set()
        while k in links and k not in been:
            been.add(k)
            if links[k]["canonical_user_id"] is not None:
                return "member", int(links[k]["canonical_user_id"])
            k = _key(links[k]["canonical_proxy_name"])
        return "guest", k
    return _count(chat_id, person)


def _count(chat_id: int, person) -> dict:
    """{person: numbers}; person(user_id, name, rollcall_id) says whose a row is."""
    p = db.ph()
    people: dict = {}

    def of(who):
        return people.setdefault(who, {"games": {}, "ghosts": 0, "late": set(), "balance": 0})

    order = [g["id"] for g in _rows(
        f"SELECT r.id FROM rollcalls r WHERE r.chat_id = {p} AND {db._completed_sql('r')} "
        f"ORDER BY r.ended_at, r.id", chat_id)]
    done = set(order)
    absent = {(r["rollcall_id"], person(r["user_id"], r["proxy_name"], r["rollcall_id"])
               if r["proxy_name"] is None else (_key(r["proxy_name"]),)) for r in _rows(
        f"SELECT rollcall_id, user_id, proxy_name FROM ghost_events WHERE chat_id = {p}", chat_id)}
    for r in _rows(f"SELECT u.rollcall_id, u.user_id, NULL AS name, u.status FROM users u "
                   f"JOIN rollcalls r ON r.id = u.rollcall_id WHERE r.chat_id = {p} UNION ALL "
                   f"SELECT pu.rollcall_id, NULL, pu.name, pu.status FROM proxy_users pu "
                   f"JOIN rollcalls r ON r.id = pu.rollcall_id WHERE r.chat_id = {p}", chat_id, chat_id):
        rc = r["rollcall_id"]
        if r["user_id"] is None and not r["name"]:
            continue
        who = person(r["user_id"], r["name"], rc)
        games = of(who)["games"]
        if rc not in done:
            continue
        # A no-show is one entry's, as today: the member's or that guest name's.
        gone = (rc, who if r["name"] is None else (_key(r["name"]),)) in absent
        g = games.setdefault(rc, {"played": False, "answer": None})
        g["played"] = g["played"] or (r["status"] == "in" and not gone)
        if _RANK.get(r["status"], 0) > _RANK.get(g["answer"], 0):
            g["answer"] = r["status"]
    for r in _rows(f"SELECT user_id, proxy_name, ghost_count FROM ghost_records WHERE chat_id = {p}", chat_id):
        of(person(None if r["proxy_name"] is not None else r["user_id"],
                  r["proxy_name"]))["ghosts"] += int(r["ghost_count"] or 0)
    for r in _rows(f"SELECT rollcall_id, user_id, proxy_name FROM late_arrivals WHERE chat_id = {p}", chat_id):
        if r["rollcall_id"] in done:
            of(person(None if r["proxy_name"] is not None else r["user_id"],
                      r["proxy_name"], r["rollcall_id"]))["late"].add(r["rollcall_id"])
    for r in _rows(f"SELECT rollcall_id, user_id, member_name, {db._AMOUNT} AS amount FROM dues_entries "
                   f"WHERE chat_id = {p}", chat_id):
        of(person(r["user_id"], r["member_name"], r["rollcall_id"]))["balance"] += int(r["amount"] or 0)

    out = {}
    for who, d in people.items():
        answers = Counter(g["answer"] for g in d["games"].values())
        run = best = 0
        for gid in order:
            run = run + 1 if d["games"].get(gid, {}).get("played") else 0
            best = max(best, run)
        out[who] = {"Played": sum(g["played"] for g in d["games"].values()), "Voted in": len(d["games"]),
                    "IN": answers["in"], "OUT": answers["out"], "MAYBE": answers["maybe"],
                    "Waiting": answers["waitlist"], "Streak now": run, "Best streak": best,
                    "No-shows": d["ghosts"], "Late": len(d["late"]), "Balance": d["balance"],
                    "_games": {i for i, g in d["games"].items() if g["played"]}}
    return out


def _today(chat_id: int, who: tuple, label: str, balances: dict) -> dict:
    """The numbers this person is shown now, from the code the bot runs."""
    from services import identity
    s = identity.identity_stats(chat_id, **({"user_id": who[1]} if who[0] == "member" else {"proxy_name": label}))
    return {"Played": s["sessions_attended"], "Voted in": s["total_sessions_voted"], "IN": s["total_in_votes"],
            "OUT": s["total_out_votes"], "MAYBE": s["total_maybe_votes"], "Waiting": s["total_waitlist_finals"],
            "Streak now": s["current_streak"], "Best streak": s["best_streak"], "No-shows": s["ghost_count"],
            "Late": s["late_arrivals"],
            "Balance": balances.pop(who if who[0] == "member" else ("guest", _key(label)), 0)}


def compare(chat_id: int, name_of=str) -> dict:
    """{"people", "numbers", "problems": [text]} — no problems means the ids
    give exactly what the group sees today: every person's stats, balance and
    yearly review, and nobody on a list is without an id. name_of: how a
    guest's name is written in a problem (the nightly audit hides it)."""
    from services import review
    ids, labels = _by_id(chat_id)
    balances = {(("member", int(b["user_id"])) if b["user_id"] is not None else ("guest", _key(b["member_name"]))):
                int(b["balance"] or 0) for b in db.get_all_dues_balances(chat_id)}
    problems, n = [], 0
    by_name = _by_name(chat_id)
    for who, got in ids.items():
        old = by_name.pop(who if who[0] == "member" else ("guest", _key(labels[who])), None) or {}
        problems += [f"{name_of(labels[who]) if who[0] == 'guest' else f'member {who[1]}'}: {what.strip('_')} "
                     f"by name isn't what it is by id" for what, value in got.items() if old.get(what) != value]
        shown = _today(chat_id, who, labels[who], balances)
        name = name_of(labels[who]) if who[0] == "guest" else f"member {who[1]}"
        for what, value in shown.items():
            n += 1
            if got[what] != value:
                problems.append(f"{name}: {what} is {value} today, {got[what]} by id")
    problems += [f"{name_of(k[1]) if k[0] == 'guest' else f'member {k[1]}'}: has numbers by name, none by id"
                 for k, d in by_name.items() if any(d.values())]
    problems += [f"{name_of(k[1]) if k[0] == 'guest' else k[1]}: owes {v} today, has no id"
                 for k, v in balances.items()]
    filed = {(r["rollcall_id"], r["name_key"]) for r in _rows(
        f"SELECT g.rollcall_id, g.name_key FROM guest_games g JOIN rollcalls r ON r.id = g.rollcall_id "
        f"WHERE r.chat_id = {db.ph()}", chat_id)}
    problems += [f"{name_of(r['name'])}: on game {r['rollcall_id']} without an id" for r in _rows(
        f"SELECT pu.rollcall_id, pu.name FROM proxy_users pu JOIN rollcalls r ON r.id = pu.rollcall_id "
        f"WHERE r.chat_id = {db.ph()} ORDER BY pu.id", chat_id)
        if _key(r["name"]) and (r["rollcall_id"], _key(r["name"])) not in filed]

    key_of = {w: ("real", w[1]) if w[0] == "member" else ("proxy", _key(labels[w])) for w in ids}
    tz = review._group_tz(chat_id)
    for year in sorted({d.year for d in (review.game_day(g, tz) for g in db.get_completed_games(chat_id)) if d}):
        r = review.year_review(chat_id, year)
        played = {g["id"] for g in r["games"]}
        shown = {(q["key"][0], _key(q["key"][1]) if q["key"][0] == "proxy" else q["key"][1]): q["played"]
                 for q in r["people"] + r["unnamed"] if q["played"]}
        mine = {key_of[w]: len(d["_games"] & played) for w, d in ids.items() if d["_games"] & played}
        n += len(shown.keys() | mine.keys())
        for k in sorted(shown.keys() | mine.keys(), key=str):
            if shown.get(k, 0) != mine.get(k, 0):
                problems.append(f"{name_of(k[1]) if k[0] == 'proxy' else k[1]}: {year} review says {shown.get(k, 0)} games, {mine.get(k, 0)} by id")
    return {"people": len(ids), "numbers": n, "problems": problems}


# ── What only the owner knows ──────────────────────────────────────────────

def unclear(chat_id: int) -> dict:
    """{"stand_ins": [{name, day, title, note, added_by}], "noted": [(name, {note: games})],
    "alike": [(a, b)]}: "+1" entries, each game's maybe someone else; one name
    with different notes ("/sif Zubin K" is stored as Zubin, note K); and names
    that look like one person but were never merged or told apart."""
    from services import identity, review
    from services.rename import is_stand_in
    tz = review._group_tz(chat_id)
    stand_ins, notes, spelled = [], {}, {}
    for r in _rows(
            f"SELECT r.id, r.title, r.finalize_date, r.created_at, r.ended_at, r.timezone, pu.name, pu.comment, "
            f"pu.proxy_owner_id FROM proxy_users pu JOIN rollcalls r ON r.id = pu.rollcall_id "
            f"WHERE r.chat_id = {db.ph()} ORDER BY r.id", chat_id):
        if not is_stand_in(r["name"]):
            spelled[_key(r["name"])] = r["name"]
            if (r["comment"] or "").strip():
                notes.setdefault(_key(r["name"]), Counter())[r["comment"].strip().casefold()] += 1
        else:
            stand_ins.append({
                "name": r["name"], "day": str(review.game_day(r, tz) or ""), "title": r["title"] or "Rollcall",
                "note": r["comment"] or "",
                "added_by": db._member_display_name(chat_id, r["proxy_owner_id"]) if r["proxy_owner_id"] else ""})
    alike = [(s["alias_proxy_name"], s.get("candidate_proxy_name")
              or f"{db._member_display_name(chat_id, s['candidate_user_id'])} (member)")
             for s in identity.list_suggestions(chat_id) if not is_stand_in(s["alias_proxy_name"])]
    return {"stand_ins": stand_ins, "alike": alike,
            "noted": [(spelled[k], dict(c)) for k, c in sorted(notes.items()) if len(c) > 1]}
