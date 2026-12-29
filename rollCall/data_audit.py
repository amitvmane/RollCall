"""
Data audit: numbers that must agree, checked against each other on real data.

Every check here is a rule that holds for ANY group, however old its data —
"Played ≤ Voted in", "the balances add up to the ledger", "nobody waits while
a spot is free". The stats bug of 2026-12-10 ("Played 53, Voted in 43") passed
every test because tests build fresh data, where a counter and the history it
summarises always agree; only real, older data disagreed. So these checks run
on real data: nightly on the newest backup (scripts/data_audit.py, from the
db-backup sidecar, reported on /health → watchdog), in CI on a database aged to
look like prod's past (integration_tests/test_data_audit_legacy.py), and on
demand with `make data-audit`.

Each check takes a chat id and returns a list of problems (plain strings that
name people by id, never by name, unless names=True). Read-only: nothing here
writes. Portable SQL (db.ph(), dialect booleans) so the CI run covers Postgres.

    run_chat(chat_id)         → {"stats": [...], "money": [...], ...}
    ledger_fingerprint()      → per-row digests of the append-only tables
    ledger_changes(old, new)  → rows that changed or vanished since `old`
"""
from __future__ import annotations

import hashlib
import logging

import db
import money as _money

CHECKS = ("stats", "money", "rollcalls", "admins", "guest_ids")
LEDGER_TABLES = {
    "dues_entries": ("id", "chat_id", "rollcall_id", "user_id", "member_name",
                     "entry_type", "amount", "created_at"),
    "fund_transactions": ("id", "chat_id", "rollcall_id", "txn_type", "amount", "created_at"),
}


# ── helpers ────────────────────────────────────────────────────────────────

def _rows(sql: str, *args) -> list[dict]:
    with db._cursor() as cur:
        cur.execute(sql, args)
        return [dict(r) for r in cur.fetchall()]


def _one(sql: str, *args) -> int:
    with db._cursor() as cur:
        cur.execute(sql, args)
        row = cur.fetchone()
    if row is None:
        return 0
    val = list(row.values())[0] if isinstance(row, dict) else row[0]
    return int(val or 0)


def _false() -> str:
    return "FALSE" if db.db_type == "postgresql" else "0"


def _guest_tag(name: str | None) -> str:
    # Stable across runs (hash() is salted per process) and not the name.
    return "guest #" + hashlib.sha1((name or "").lower().encode()).hexdigest()[:6]


def _who(entry: dict, names: bool) -> str:
    if names:
        return str(entry.get("display_name") or entry.get("member_name")
                   or entry.get("proxy_name") or entry.get("user_id"))
    if entry.get("user_id"):
        return f"member {entry['user_id']}"
    return _guest_tag(entry.get("display_name") or entry.get("member_name")
                      or entry.get("proxy_name"))


def audited_chats() -> list[int]:
    """Every chat with any game or any money — the ones that have numbers."""
    ids = {r["chat_id"] for r in _rows("SELECT DISTINCT chat_id FROM rollcalls")}
    ids |= {r["chat_id"] for r in _rows("SELECT DISTINCT chat_id FROM dues_entries")}
    ids |= {r["chat_id"] for r in _rows("SELECT DISTINCT chat_id FROM fund_transactions")}
    ids |= {r["chat_id"] for r in _rows("SELECT DISTINCT chat_id FROM web_admins")}
    return sorted(ids)


def run_chat(chat_id: int, names: bool = False, only: tuple = CHECKS) -> dict[str, list[str]]:
    """Every check for one chat. A check that crashes reports that as its
    problem — an audit that silently skips is the failure it exists to end."""
    out = {}
    for name in only:
        fn = _CHECK_FNS[name]
        try:
            out[name] = fn(chat_id, names)
        except Exception as e:                      # noqa: BLE001
            logging.exception("data audit check %s crashed for chat %s", name, chat_id)
            out[name] = [f"check crashed: {type(e).__name__}: {e}"]
    return out


# ── stats: every number on a card agrees with the others and with history ─

def check_stats(chat_id: int, names: bool = False) -> list[str]:
    from services import stats as stats_svc
    ph, f = db.ph(), _false()
    fails: list[str] = []
    games = db.get_chat_ended_rollcall_count(chat_id)
    board = stats_svc.leaderboard(chat_id, limit=10_000, players_only=False, unnamed=True)["entries"]
    players = [e for e in board if e["sessions_attended"] > 0 and e["rank"]]      # not an unnamed "+1"
    gs = stats_svc.group_stats(chat_id)
    n_players = gs["real_participants"] + gs["proxy_participants"]
    if n_players != len(players):
        fails.append(f"Players {n_players} ≠ {len(players)} people on the board who played")
    # Turn-outs count IN rows on game lists; Played counts each person's
    # games once. They differ only when one person was listed twice in a game
    # (a guest add and their own vote, merged later), so played ≤ turn-outs.
    if sum(e["sessions_attended"] for e in board) > gs["total_attendance_slots"]:
        fails.append(f"turn-outs {gs['total_attendance_slots']} < sum of played "
                     f"{sum(e['sessions_attended'] for e in board)}")

    completed = f"r.is_active = {f} AND COALESCE(r.is_cancelled, {f}) = {f}"
    absent = {(g["rollcall_id"], (g["proxy_name"] or "").casefold()) for g in _rows(
        f"SELECT rollcall_id, proxy_name FROM ghost_events WHERE chat_id = {ph} AND user_id IS NULL", chat_id)}
    guest_ins = {(g["id"], g["name"].casefold()) for g in _rows(
        f"SELECT r.id, p.name FROM proxy_users p JOIN rollcalls r ON r.id = p.rollcall_id "
        f"WHERE r.chat_id = {ph} AND {completed} AND p.status = 'in' AND p.name IS NOT NULL", chat_id)} - absent
    portal_rows: dict = {}
    ghost_board = {(("proxy", (g["proxy_name"] or "").lower()) if g.get("proxy_name")
                    else ("user", g["user_id"])): int(g["ghost_count"] or 0)
                   for g in db.get_ghost_leaderboard(chat_id, unnamed=True)}
    ghosts = dict(ghost_board)
    for e in board:
        p = (stats_svc.personal_stats(chat_id, e["user_id"]) if e["kind"] == "real"
             else stats_svc.proxy_stats(chat_id, e["display_name"]))
        played, voted = p["sessions_attended"], p["total_sessions_voted"]
        parts = (p["total_in_votes"] + p["total_out_votes"] + p["total_maybe_votes"]
                 + p.get("total_waitlist_finals", 0))
        w = _who(e, names)
        if not (played <= voted <= games):
            fails.append(f"{w}: played {played}, voted in {voted}, games {games}")
        if parts != voted:
            fails.append(f"{w}: answers add to {parts}, voted in {voted}")
        if (e["sessions_attended"], e["total_sessions_voted"]) != (played, voted):
            fails.append(f"{w}: leaderboard {e['sessions_attended']}/{e['total_sessions_voted']} "
                         f"≠ /stats {played}/{voted}")
        # No-shows: the person's card and the 👻 board (/absent_stats) read
        # the same records; they differ only if one folds names (merges,
        # capitals) the other doesn't.
        key = (("user", e["user_id"]) if e["kind"] == "real"
               else ("proxy", (e["display_name"] or "").lower()))
        if int(p.get("ghost_count") or 0) != ghosts.pop(key, 0):
            fails.append(f"{w}: no-shows on /stats {p.get('ghost_count')} ≠ "
                         f"👻 board {ghost_board.get(key, 0)}")
        if p["best_streak"] and not (p["current_streak"] <= p["best_streak"] <= played):
            fails.append(f"{w}: streaks current {p['current_streak']} best {p['best_streak']} "
                         f"played {played}")
        if e["kind"] != "real":
            continue
        uid = e["user_id"]
        # An independent recount, straight from the game rows: distinct games
        # they played under their own id or any guest name merged into them.
        # Names compared in Python: LOWER() leaves "É" alone on SQLite.
        aliases = {a["alias_proxy_name"].casefold() for a in _rows(
            f"""SELECT alias_proxy_name FROM identity_links
                WHERE chat_id = {ph} AND canonical_user_id = {ph} AND status = 'linked'
                  AND alias_proxy_name IS NOT NULL""", chat_id, uid)}
        own = {r["id"] for r in _rows(
            f"""SELECT r.id FROM users u JOIN rollcalls r ON r.id = u.rollcall_id
                WHERE r.chat_id = {ph} AND u.user_id = {ph} AND {completed} AND u.status = 'in'
                  AND NOT EXISTS (SELECT 1 FROM ghost_events g
                                  WHERE g.rollcall_id = r.id AND g.user_id = u.user_id)""", chat_id, uid)}
        if aliases:
            own |= {i for i, n in guest_ins if n in aliases}
        own = len(own)
        if own != played:
            fails.append(f"{w}: played {played} ≠ independent recount {own}")
        if played:
            rank = db.get_user_rank_in_chat(chat_id, uid)
            if rank is None or rank > n_players:
                fails.append(f"{w}: rank {rank} of {n_players} players")
        if uid not in portal_rows:
            portal_rows[uid] = {r["chat_id"]: r for r in db.get_user_voted_chats(uid)}
        pr = portal_rows[uid].get(chat_id)
        if pr is None:
            fails.append(f"{w}: group missing from their portal")
        elif (int(pr["sessions_attended"]), int(pr["total_voted"])) != (played, voted):
            fails.append(f"{w}: portal {pr['sessions_attended']}/{pr['total_voted']} "
                         f"≠ /stats {played}/{voted}")

    for (kind, ident), n in ghosts.items():
        if n:
            fails.append(f"{_who({'user_id': ident} if kind == 'user' else {'display_name': ident}, names)}: "
                         f"{n} no-show(s) on the 👻 board, not on the leaderboard")

    # The yearly / monthly reviews (services/review) count all of time the
    # same way as the board: same games, same people, same numbers each.
    import datetime as _d
    from services import review as review_svc
    allt = review_svc.period(chat_id, _d.date(1970, 1, 1), _d.date(2100, 1, 1))
    if allt["game_count"] != games:
        fails.append(f"review counts {allt['game_count']} games, /stats {games}")
    on_board = {(("real", e["user_id"]) if e["kind"] == "real"
                 else ("proxy", (e["display_name"] or "").lower())): e for e in board}
    for p in allt["people"] + allt["unnamed"]:
        e = on_board.get(p["key"])
        if e is None:
            fails.append(f"{_who({'user_id': p['key'][1]} if p['kind'] == 'real' else {'display_name': p['name']}, names)}: "
                         "in the review, not on the leaderboard")
        elif (p["played"], p["voted"]) != (e["sessions_attended"], e["total_sessions_voted"]):
            fails.append(f"{_who(e, names)}: review {p['played']}/{p['voted']} "
                         f"≠ leaderboard {e['sessions_attended']}/{e['total_sessions_voted']}")
    in_review = {p["key"] for p in allt["people"] + allt["unnamed"]}
    for key, e in on_board.items():
        if key not in in_review and e["total_sessions_voted"]:
            fails.append(f"{_who(e, names)}: on the leaderboard, missing from the review")

    # A late arrival (services/late_arrivals) is someone who was IN on that
    # game — never a no-show on it too.
    for r in _rows(f"""SELECT la.rollcall_id, la.who_key, la.user_id, la.proxy_name FROM late_arrivals la
                       WHERE la.chat_id = {ph}""", chat_id):
        if r["user_id"] is not None:
            was_in = _one(f"SELECT COUNT(*) FROM users WHERE rollcall_id = {ph} AND user_id = {ph} "
                          f"AND status = 'in'", r["rollcall_id"], r["user_id"])
            ghosted = _one(f"SELECT COUNT(*) FROM ghost_events WHERE rollcall_id = {ph} AND user_id = {ph}",
                           r["rollcall_id"], r["user_id"])
            who = _who({"user_id": r["user_id"]}, names)
        else:
            k = r["proxy_name"].casefold()          # LOWER() leaves "É" alone on SQLite
            was_in = any((x["n"] or "").casefold() == k for x in _rows(
                f"SELECT name AS n FROM proxy_users WHERE rollcall_id = {ph} AND status = 'in'", r["rollcall_id"]))
            ghosted = any((x["n"] or "").casefold() == k for x in _rows(
                f"SELECT proxy_name AS n FROM ghost_events WHERE rollcall_id = {ph} AND user_id IS NULL",
                r["rollcall_id"]))
            who = _who({"display_name": r["proxy_name"]}, names)
        if not was_in:
            fails.append(f"{who}: marked late for game {r['rollcall_id']} but wasn't IN")
        elif ghosted:
            fails.append(f"{who}: marked both late and a no-show for game {r['rollcall_id']}")
    return fails


# ── money: balances shown = the ledger, closures add up ────────────────────

def check_money(chat_id: int, names: bool = False) -> list[str]:
    from services import dues as dues_svc
    from services import guest_ids
    ph = db.ph()
    fails: list[str] = []
    ledger = _one(f"SELECT COALESCE(SUM({db._AMOUNT}), 0) FROM dues_entries WHERE chat_id = {ph}", chat_id)
    balances = db.get_all_dues_balances(chat_id, nonzero_only=False)
    shown = sum(int(b["balance"] or 0) for b in balances)
    if shown != ledger:
        fails.append(f"dues balances add to {_money.fmt(chat_id, shown)}, ledger sums to {_money.fmt(chat_id, ledger)}")

    seen: dict = {}
    for b in balances:
        if b.get("user_id") is not None:
            key = ("user", b["user_id"])
            one = db.get_dues_balance(chat_id, user_id=b["user_id"])
        else:
            them = guest_ids.who(chat_id).person(None, b["member_name"])
            key = ("proxy", (them["proxy_name"] or "").casefold())
            one = db.get_dues_balance(chat_id, member_name=b["member_name"])
        w = _who(b, names)
        if key in seen:
            fails.append(f"{w}: listed twice in the dues balances")
        seen[key] = True
        if one != int(b["balance"] or 0):
            fails.append(f"{w}: own balance {_money.fmt(chat_id, one)} ≠ {_money.fmt(chat_id, b['balance'])} in the group list")
        elif one > 0:
            # What it is for must add up to it: ₹115 was once shown as ₹230.
            who = (b.get("user_id"), None if b.get("user_id") is not None else b["member_name"])
            parts = sum(p["amount"] for p in dues_svc.payees(chat_id, *who))
            games = sum(g["amount"] for g in dues_svc.by_game(chat_id, *who))
            if not parts == games == one:
                fails.append(f"{w}: owes {_money.fmt(chat_id, one)}, but who to pay adds up to "
                             f"{_money.fmt(chat_id, parts)} and the games to {_money.fmt(chat_id, games)}")

    fund_rows = _one(f"SELECT COALESCE(SUM({db._AMOUNT}), 0) FROM fund_transactions WHERE chat_id = {ph}",
                     chat_id)
    if db.get_fund_balance(chat_id) != fund_rows:
        fails.append(f"fund balance {_money.fmt(chat_id, db.get_fund_balance(chat_id))} ≠ transactions {_money.fmt(chat_id, fund_rows)}")

    for c in db.get_game_closures(chat_id):
        # What players handed a collector who paid the ground is counted
        # against that collector, once.
        handed = dues_svc._collected(c["rollcall_id"]) if c["collector_paid_ground"] and c["collector_uid"] else 0
        counted = _one(f"SELECT COALESCE(SUM({db._AMOUNT}), 0) FROM dues_entries WHERE rollcall_id = {ph} "
                       f"AND entry_type = 'received'", c["rollcall_id"])
        if handed != counted:
            fails.append(f"game {c['rollcall_id']}: collector was handed {_money.fmt(chat_id, handed)}, "
                         f"{_money.fmt(chat_id, counted)} counted")
        net = int(c["ground_cost"]) - int(c["subsidy"] or 0)
        per_head, n, rem = int(c["per_head"]), int(c["in_count"]), int(c["remainder"] or 0)
        if per_head < 0 or rem < 0:
            fails.append(f"game {c['rollcall_id']} closure: per head {_money.fmt(chat_id, per_head)}, remainder {_money.fmt(chat_id, rem)}")
        elif per_head * n - net != rem:
            fails.append(f"game {c['rollcall_id']} closure: {_money.fmt(chat_id, per_head)} × {n} − {_money.fmt(chat_id, net)} "
                         f"= {_money.fmt(chat_id, per_head * n - net)}, stored remainder {_money.fmt(chat_id, rem)}")
    return fails


# ── open rollcalls: lists, limit, waitlist, teams ─────────────────────────

def check_rollcalls(chat_id: int, names: bool = False) -> list[str]:
    from models import RollCall
    from services import teams as teams_svc
    fails: list[str] = []
    for row in db.get_active_rollcalls(chat_id):
        rid = row["id"]
        rc = RollCall(title="", db_id=rid)
        where: dict = {}
        for label, lst in (("IN", rc.inList), ("OUT", rc.outList),
                           ("MAYBE", rc.maybeList), ("WAITLIST", rc.waitList)):
            for u in lst:
                where.setdefault(teams_svc.who_key(u), []).append(label)
        for key, lists in where.items():
            if len(lists) > 1:
                fails.append(f"game {rid}: one person on {' and '.join(lists)}"
                             + (f" ({key})" if names else ""))
        limit = rc.inListLimit
        if limit is not None and len(rc.inList) > int(limit):
            fails.append(f"game {rid}: {len(rc.inList)} IN over a limit of {limit}")
        if rc.waitList and (limit is None or len(rc.inList) < int(limit)):
            fails.append(f"game {rid}: {len(rc.waitList)} waiting while "
                         + ("there is no limit" if limit is None
                            else f"{int(limit) - len(rc.inList)} spot(s) are free"))
        if int(row.get("teams_count") or 0) >= teams_svc.MIN_TEAMS:
            # The sheet people see (/teams, web) is view(): the stored rows
            # reconciled with the IN list at read time. Stored rows legitimately
            # differ from IN (a player who left keeps a vacancy until someone
            # fills it), so comparing THEM to IN would only raise false alarms.
            # This runs the real view on real data: a crash, a duplicate or a
            # stranger on what members see is reported.
            v = teams_svc.view(rc)
            on_teams = [p["key"] for t in v["teams"] for p in t["players"]]
            in_keys = [teams_svc.who_key(u) for u in rc.inList]
            if sorted(on_teams) != sorted(in_keys):
                extra = len(set(on_teams) - set(in_keys))
                missing = len(set(in_keys) - set(on_teams))
                dup = len(on_teams) - len(set(on_teams))
                fails.append(f"game {rid}: team sheet ≠ IN list "
                             f"({missing} IN not on a team, {extra} on a team not IN, {dup} twice)")
    # Published team versions (services/teams): only for an open game, at
    # most db.TEAM_VERSIONS_KEPT each — db.end_rollcall deletes them, publish
    # keeps the newest. Anything else is unbounded growth or a missed delete.
    t = "TRUE" if db.db_type == "postgresql" else "1"
    for r in _rows(f"""SELECT v.rollcall_id, COUNT(*) AS n,
                              MAX(CASE WHEN r.is_active = {t} THEN 1 ELSE 0 END) AS open_game
                       FROM rollcall_team_versions v JOIN rollcalls r ON r.id = v.rollcall_id
                       WHERE r.chat_id = {db.ph()}
                       GROUP BY v.rollcall_id""", chat_id):
        n = int(r["n"] or 0)
        if not int(r["open_game"] or 0):
            fails.append(f"game {r['rollcall_id']}: {n} saved team version(s) after it ended")
        elif n > db.TEAM_VERSIONS_KEPT:
            fails.append(f"game {r['rollcall_id']}: {n} saved team versions, "
                         f"more than the {db.TEAM_VERSIONS_KEPT} kept")
    return fails


# ── admins: a group that only trusts its own list must have an owner ──────

def check_admins(chat_id: int, names: bool = False) -> list[str]:
    import identity_space
    ph = db.ph()
    fails: list[str] = []
    row = _rows(f"SELECT admin_source FROM chats WHERE chat_id = {ph}", chat_id)
    source = (row[0]["admin_source"] if row else None) or "platform"
    web_only = identity_space.is_local_chat(chat_id)
    owners = db.count_web_admin_owners(chat_id)
    if (source == "local" or web_only) and owners == 0:
        fails.append("no owner, and the group reads admins only from its own list — "
                     "nobody can administer it")
    if web_only and source != "local":
        fails.append(f"web-only group with admin_source '{source}' (must be 'local')")
    grants = db.list_web_admins(chat_id)
    if grants and owners == 0 and not (source == "local" or web_only):
        fails.append(f"{len(grants)} web admin(s) but no owner (the boot repair should have "
                     "promoted the earliest)")
    return fails


# ── guest ids: counted through them, every number is the one people see ───

def check_guest_ids(chat_id: int, names: bool = False) -> list[str]:
    from services import guest_ids
    if not _one("SELECT COUNT(*) FROM guests"):
        return []                                   # a snapshot from before the ids
    return guest_ids.compare(chat_id, str if names else _guest_tag)["problems"]


_CHECK_FNS = {"stats": check_stats, "money": check_money, "rollcalls": check_rollcalls,
              "admins": check_admins, "guest_ids": check_guest_ids}


# ── ledger: append-only means yesterday's rows are still there, unchanged ─

def ledger_fingerprint() -> dict:
    """{table: {row id (str): 12-hex digest}} for the append-only tables."""
    out = {}
    for table, cols in LEDGER_TABLES.items():
        digests = {}
        for r in _rows(f"SELECT {', '.join(cols)} FROM {table} ORDER BY id"):
            raw = "\x1f".join("" if r[c] is None else str(r[c]) for c in cols)
            digests[str(r["id"])] = hashlib.sha256(raw.encode()).hexdigest()[:12]
        out[table] = digests
    return out


def ledger_changes(old: dict, new: dict) -> list[str]:
    """Rows present in `old` that are gone or different in `new`. New rows
    are the ledger working; anything else broke the append-only rule (or the
    database was restored from an older copy — worth knowing either way)."""
    fails = []
    for table in LEDGER_TABLES:
        before, after = old.get(table) or {}, new.get(table) or {}
        gone = [i for i in before if i not in after]
        changed = [i for i in before if i in after and after[i] != before[i]]
        if gone:
            fails.append(f"{table}: {len(gone)} row(s) deleted since the last audit "
                         f"(ids {', '.join(sorted(gone, key=int)[:10])})")
        if changed:
            fails.append(f"{table}: {len(changed)} row(s) changed since the last audit "
                         f"(ids {', '.join(sorted(changed, key=int)[:10])})")
    return fails
