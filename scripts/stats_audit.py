"""
Stats audit: check every group's numbers in a real database against each
other and against an independent recount — evidence, not a promise.

    python scripts/stats_audit.py /path/to/rollcall-backup.db   (or .db.gz)
    make stats-audit                                            (on the server: newest snapshot)
    python scripts/stats_audit.py backup.db --chat -100123   # one group
    python scripts/stats_audit.py backup.db --names           # show names (local use)

Works on a COPY: the file is copied (or un-gzipped) to a temp folder first (the app migrates
the schema on open, as prod does on boot), so the backup itself is never
written. Nothing leaves this machine. Output names members by id unless
--names is given.

Per group it checks, for every person (members and guest names, merged
aliases folded):
  - Played ≤ Voted in ≤ Games, and IN+OUT+MAYBE+WAITLIST = Voted in
  - /stats card = leaderboard row = portal row (played, voted in)
  - Played = an independent SQL recount straight from the game rows
  - best streak ≥ current streak, best streak ≤ played
  - rank ≤ Players, and Players = people on the board who played
  - group turn-outs = the sum of everyone's played games
  - each game's IN/OUT/MAYBE in history = its rows
Exit code 1 if anything fails.
"""
import argparse
import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    ap.add_argument("db", help="SQLite backup file (read via a temporary copy)")
    ap.add_argument("--chat", type=int, help="only this chat id")
    ap.add_argument("--names", action="store_true", help="print names instead of ids")
    args = ap.parse_args()

    src = os.path.abspath(args.db)
    work = os.path.join(tempfile.mkdtemp(prefix="stats_audit_"), "copy.db")
    if src.endswith(".gz"):                     # a db-backup snapshot
        import gzip
        with gzip.open(src, "rb") as fin, open(work, "wb") as fout:
            shutil.copyfileobj(fin, fout)
    else:
        shutil.copyfile(src, work)
    with sqlite3.connect(work) as probe:        # a real RollCall SQLite file?
        probe.execute("SELECT 1 FROM rollcalls LIMIT 1")

    os.environ["DATABASE_URL"] = "sqlite:///" + work
    os.environ.setdefault("TELEGRAM_TOKEN", "999999:stats_audit_dummy")
    os.environ.pop("MEMORY_MODE", None)
    sys.path.insert(0, os.path.join(ROOT, "rollCall"))
    import logging
    logging.disable(logging.WARNING)
    import db
    from services import stats as stats_svc

    conn = sqlite3.connect(work)
    conn.row_factory = sqlite3.Row
    q = lambda sql, *a: conn.execute(sql, a).fetchall()   # noqa: E731

    chats = [r["chat_id"] for r in q(
        "SELECT DISTINCT chat_id FROM rollcalls WHERE is_active = 0 AND COALESCE(is_cancelled, 0) = 0")]
    if args.chat:
        chats = [c for c in chats if c == args.chat]

    total_fail = 0
    for chat in chats:
        fails = []
        who = lambda e: (e.get("display_name") if args.names else   # noqa: E731
                         (f"member {e['user_id']}" if e.get("user_id") else f"guest #{abs(hash(e.get('proxy_name'))) % 10000}"))
        games = db.get_chat_ended_rollcall_count(chat)
        board = stats_svc.leaderboard(chat, limit=10_000, players_only=False)["entries"]
        players = [e for e in board if e["sessions_attended"] > 0]
        gs = stats_svc.group_stats(chat)
        n_players = gs["real_participants"] + gs["proxy_participants"]
        if n_players != len(players):
            fails.append(f"Players {n_players} ≠ {len(players)} people on the board who played")
        if gs["total_attendance_slots"] != sum(e["sessions_attended"] for e in board):
            fails.append(f"turn-outs {gs['total_attendance_slots']} ≠ sum of played "
                         f"{sum(e['sessions_attended'] for e in board)}")
        portal_cache = {}
        for e in board:
            p = (stats_svc.personal_stats(chat, e["user_id"]) if e["kind"] == "real"
                 else stats_svc.proxy_stats(chat, e["display_name"]))
            played, voted = p["sessions_attended"], p["total_sessions_voted"]
            parts = (p["total_in_votes"] + p["total_out_votes"] + p["total_maybe_votes"]
                     + p.get("total_waitlist_finals", 0))
            w = who(e)
            if not (played <= voted <= games):
                fails.append(f"{w}: played {played}, voted in {voted}, games {games}")
            if parts != voted:
                fails.append(f"{w}: answers add to {parts}, voted in {voted}")
            if (e["sessions_attended"], e["total_sessions_voted"]) != (played, voted):
                fails.append(f"{w}: leaderboard {e['sessions_attended']}/{e['total_sessions_voted']} "
                             f"≠ /stats {played}/{voted}")
            if not (p["current_streak"] <= p["best_streak"] <= max(played, 0) or p["best_streak"] == 0):
                fails.append(f"{w}: streaks current {p['current_streak']} best {p['best_streak']} played {played}")
            if e["kind"] == "real":
                uid = e["user_id"]
                own = q("""SELECT COUNT(*) n FROM users u JOIN rollcalls r ON r.id = u.rollcall_id
                           WHERE r.chat_id = ? AND u.user_id = ? AND r.is_active = 0
                             AND COALESCE(r.is_cancelled, 0) = 0 AND u.status = 'in'
                             AND NOT EXISTS (SELECT 1 FROM ghost_events g
                                             WHERE g.rollcall_id = r.id AND g.user_id = u.user_id)""",
                        chat, uid)[0]["n"]
                aliases = [a["alias_proxy_name"] for a in q(
                    "SELECT alias_proxy_name FROM identity_links WHERE chat_id = ? AND canonical_user_id = ? AND status = 'linked' "
                    "AND alias_proxy_name IS NOT NULL", chat, uid)] if _has(q, "identity_links") else []
                for a in aliases:
                    own += q("""SELECT COUNT(*) n FROM proxy_users p JOIN rollcalls r ON r.id = p.rollcall_id
                                WHERE r.chat_id = ? AND LOWER(p.name) = LOWER(?) AND r.is_active = 0
                                  AND COALESCE(r.is_cancelled, 0) = 0 AND p.status = 'in'
                                  AND NOT EXISTS (SELECT 1 FROM ghost_events g WHERE g.rollcall_id = r.id
                                                  AND g.user_id IS NULL AND LOWER(g.proxy_name) = LOWER(p.name))""",
                             chat, a)[0]["n"]
                if own != played:
                    fails.append(f"{w}: played {played} ≠ independent recount {own}")
                if played:
                    rank = db.get_user_rank_in_chat(chat, uid)
                    if rank is None or rank > n_players:
                        fails.append(f"{w}: rank {rank} of {n_players} players")
                if uid not in portal_cache:
                    portal_cache[uid] = {r["chat_id"]: r for r in db.get_user_voted_chats(uid)}
                pr = portal_cache[uid].get(chat)
                if pr is None:
                    fails.append(f"{w}: group missing from their portal")
                elif (int(pr["sessions_attended"]), int(pr["total_voted"])) != (played, voted):
                    fails.append(f"{w}: portal {pr['sessions_attended']}/{pr['total_voted']} ≠ /stats {played}/{voted}")
        for h in stats_svc.history(chat, limit=10_000):
            rid = h.get("rollcall_id", h.get("id"))
            for k in ("in", "out", "maybe"):
                n = (q("SELECT COUNT(*) n FROM users WHERE rollcall_id = ? AND status = ?", rid, k)[0]["n"]
                     + q("SELECT COUNT(*) n FROM proxy_users WHERE rollcall_id = ? AND status = ?", rid, k)[0]["n"])
                if h[f"{k}_count"] != n:
                    fails.append(f"game {rid}: history {k} {h[f'{k}_count']} ≠ rows {n}")

        status = "OK " if not fails else "FAIL"
        print(f"[{status}] chat {chat}: {games} games, {len(players)} players, {len(board)} people checked"
              + ("" if not fails else f" — {len(fails)} problem(s)"))
        for f in fails[:25]:
            print("       " + f)
        if len(fails) > 25:
            print(f"       … and {len(fails) - 25} more")
        total_fail += len(fails)

    print(f"\n{len(chats)} group(s) checked, {total_fail} problem(s).")
    shutil.rmtree(os.path.dirname(work), ignore_errors=True)
    return 1 if total_fail else 0


def _has(q, table: str) -> bool:
    return bool(q("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", table))


if __name__ == "__main__":
    sys.exit(main())
