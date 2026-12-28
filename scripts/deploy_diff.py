"""
Deploy diff: what every group will SEE change when the new code goes live.

Computes the numbers people read — /stats card, leaderboard, group card, dues
balances, fund — for every group in one backup, once with the code that is
running and once with the code about to be deployed, and lists what differs.
A change you meant to make (a fix) shows up as expected; one you didn't shows
up before a member reports it. On 2026-12-10 a fix to "Voted in" was the first
anyone knew those numbers had been wrong for months — this makes that kind of
shift visible on every deploy, intended or not.

    make deploy-diff            (on the server: running commit vs this checkout,
                                 newest snapshot, inside the bot image)
    make deploy                 deploy-diff, ask, then build

By hand:
    python scripts/deploy_diff.py dump --code OLD/rollCall snap.db.gz old.json
    python scripts/deploy_diff.py dump --code NEW/rollCall snap.db.gz new.json
    python scripts/deploy_diff.py compare old.json new.json [--names]

`dump` runs in its own process per code tree (the app's modules are imported
from --code) on a temporary copy of the snapshot. Only long-standing public
functions are called; one that's missing or fails in a version is recorded as
"error: …" for that number, not a crash.
"""
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile


def _guest(name: str) -> str:
    return "guest #" + hashlib.sha1((name or "").lower().encode()).hexdigest()[:6]


def _safe(fn, *a, **k):
    try:
        return fn(*a, **k)
    except Exception as e:                       # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"[:200]}


PERSON_FIELDS = {
    "sessions_attended": "Played", "total_sessions_voted": "Voted in",
    "total_in_votes": "IN answers", "total_out_votes": "OUT answers",
    "total_maybe_votes": "MAYBE answers", "total_waitlist_finals": "WAITLIST answers",
    "best_streak": "Best streak", "current_streak": "Current streak",
    "attendance_rate": "Attendance %", "voting_rate": "Voting %", "ghost_count": "Ghosts",
}
GROUP_FIELDS = ("total_rollcalls", "real_participants", "proxy_participants",
                "total_attendance_slots", "real_vote_in", "real_vote_out", "real_vote_maybe",
                "proxy_vote_in", "proxy_vote_out", "proxy_vote_maybe", "waitlist_promotions")


def dump(code: str, snapshot: str, out: str) -> int:
    tmp = tempfile.mkdtemp(prefix="deploy_diff_")
    work = os.path.join(tmp, "copy.db")
    if snapshot.endswith(".gz"):
        import gzip
        with gzip.open(snapshot, "rb") as fin, open(work, "wb") as fout:
            shutil.copyfileobj(fin, fout)
    else:
        with sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True) as s, sqlite3.connect(work) as d:
            s.backup(d)
    sqlite3.connect(work).execute("SELECT 1 FROM rollcalls LIMIT 1")
    os.environ["DATABASE_URL"] = "sqlite:///" + work
    os.environ.setdefault("TELEGRAM_TOKEN", "999999:deploy_diff_dummy")
    os.environ.pop("MEMORY_MODE", None)
    sys.path.insert(0, os.path.abspath(code))
    import logging
    logging.disable(logging.WARNING)
    import db
    db.init_db()
    import money
    from services import stats as stats_svc
    try:                       # as the bot does at start (runner.py)
        from services import guest_ids
        guest_ids.build_all()
    except (ImportError, AttributeError):
        pass                   # a version from before the guest ids

    conn = sqlite3.connect(work)
    chats = sorted({r[0] for r in conn.execute(
        "SELECT chat_id FROM rollcalls UNION SELECT chat_id FROM dues_entries")})
    result = {"code": os.path.abspath(code), "groups": {}}
    for chat in chats:
        g: dict = {"people": {}, "names": {}}
        card = _safe(stats_svc.group_stats, chat)
        g["group"] = ({k: card.get(k) for k in GROUP_FIELDS if k in card}
                      if "error" not in card else card)
        board = _safe(stats_svc.leaderboard, chat, limit=10_000)
        entries = board.get("entries", []) if isinstance(board, dict) and "error" not in board else []
        on_board = {(f"member {e['user_id']}" if e.get("kind") == "real" else _guest(e.get("display_name")))
                    for e in entries}
        # Everyone with a game row in this group, from the rows themselves —
        # not from the leaderboard, which is itself one of the things that
        # changes (before 2026-12-10 it left out anyone without a counter row).
        members = [r[0] for r in conn.execute(
            "SELECT DISTINCT u.user_id FROM users u JOIN rollcalls r ON r.id = u.rollcall_id "
            "WHERE r.chat_id = ? AND u.user_id IS NOT NULL", (chat,))]
        guests = [r[0] for r in conn.execute(
            "SELECT MIN(p.name) FROM proxy_users p JOIN rollcalls r ON r.id = p.rollcall_id "
            "WHERE r.chat_id = ? GROUP BY LOWER(p.name)", (chat,))]
        people = [(f"member {u}", "real", u) for u in members] + [(_guest(n), "guest", n) for n in guests]
        for key, kind, ident in people:
            if kind == "real":
                p = _safe(stats_svc.personal_stats, chat, ident)
                rank = _safe(db.get_user_rank_in_chat, chat, ident)
                name = (p.get("display_name") if isinstance(p, dict) else None) or str(ident)
            else:
                p = _safe(stats_svc.proxy_stats, chat, ident)
                rank, name = None, ident
            row = ({f: p.get(f) for f in PERSON_FIELDS if f in p} if "error" not in p else p)
            row["On the leaderboard"] = key in on_board
            row["Rank"] = rank if not isinstance(rank, dict) else rank.get("error")
            g["people"][key] = row
            g["names"][key] = name
        bal = _safe(db.get_all_dues_balances, chat, nonzero_only=False)
        g["dues"] = ({(f"member {b['user_id']}" if b.get("user_id") is not None
                       else _guest(b.get("member_name"))): money.number(chat, b.get("balance")) for b in bal}
                     if isinstance(bal, list) else bal)
        g["fund"] = money.number(chat, db.get_fund_balance(chat))
        result["groups"][str(chat)] = g
    with open(out, "w") as fh:
        json.dump(result, fh, ensure_ascii=False, default=str)
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"dumped {len(chats)} group(s) with {code}")
    return 0


def _fmt(v):
    return "—" if v is None else str(v)


def compare(old_path: str, new_path: str, names: bool, max_examples: int = 3) -> int:
    with open(old_path) as fh:
        old = json.load(fh)["groups"]
    with open(new_path) as fh:
        new = json.load(fh)["groups"]
    total = 0
    for chat in sorted(set(old) | set(new), key=int):
        a, b = old.get(chat, {}), new.get(chat, {})
        label = (lambda k: f"{k} ({(b.get('names') or a.get('names') or {}).get(k)})") if names \
            else (lambda k: k)
        lines: list[str] = []
        # Group card
        ga, gb = a.get("group") or {}, b.get("group") or {}
        for k in sorted(set(ga) | set(gb)):
            if ga.get(k) != gb.get(k):
                lines.append(f"group {k}: {_fmt(ga.get(k))} → {_fmt(gb.get(k))}")
        # People: which numbers moved, how many people, a few examples
        pa, pb = a.get("people") or {}, b.get("people") or {}
        joined = sorted(set(pb) - set(pa))
        left = sorted(set(pa) - set(pb))
        if joined:
            lines.append(f"{len(joined)} newly on the board: {', '.join(label(k) for k in joined[:max_examples])}"
                         + (" …" if len(joined) > max_examples else ""))
        if left:
            lines.append(f"{len(left)} no longer on the board: {', '.join(label(k) for k in left[:max_examples])}"
                         + (" …" if len(left) > max_examples else ""))
        by_field: dict = {}
        for k in sorted(set(pa) & set(pb)):
            for f in sorted(set(pa[k]) | set(pb[k])):
                if pa[k].get(f) != pb[k].get(f):
                    by_field.setdefault(f, []).append((k, pa[k].get(f), pb[k].get(f)))
        for f, changes in sorted(by_field.items()):
            title = PERSON_FIELDS.get(f, f)
            ex = "; ".join(f"{label(k)}: {_fmt(x)} → {_fmt(y)}" for k, x, y in changes[:max_examples])
            lines.append(f"{title}: {len(changes)} people change ({ex}"
                         + (" …)" if len(changes) > max_examples else ")"))
        # Money
        da, db_ = a.get("dues") or {}, b.get("dues") or {}
        if isinstance(da, dict) and isinstance(db_, dict):
            moved = [(k, da.get(k), db_.get(k)) for k in sorted(set(da) | set(db_))
                     if da.get(k) != db_.get(k)]
            if moved:
                ex = "; ".join(f"{label(k)}: ₹{_fmt(x)} → ₹{_fmt(y)}" for k, x, y in moved[:max_examples])
                lines.append(f"DUES: {len(moved)} balance(s) change ({ex}"
                             + (" …)" if len(moved) > max_examples else ")"))
        if a.get("fund") != b.get("fund"):
            lines.append(f"FUND: ₹{_fmt(a.get('fund'))} → ₹{_fmt(b.get('fund'))}")
        if lines:
            print(f"\nchat {chat}:")
            for line in lines:
                print("   " + line)
            total += len(lines)
    if total:
        print(f"\n⚠️  {total} kind(s) of number change across "
              f"{sum(1 for c in set(old) | set(new) if old.get(c) != new.get(c))} group(s). "
              "Expected for a stats/dues fix — anything else, stop and look.")
    else:
        print(f"✅ No number any member sees changes ({len(new)} group(s) compared).")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="What every group sees change between two code versions.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("dump")
    d.add_argument("--code", required=True, help="the rollCall/ folder of the version to run")
    d.add_argument("snapshot")
    d.add_argument("out")
    c = sub.add_parser("compare")
    c.add_argument("old")
    c.add_argument("new")
    c.add_argument("--names", action="store_true")
    args = ap.parse_args()
    if args.cmd == "dump":
        return dump(args.code, os.path.abspath(args.snapshot), args.out)
    return compare(args.old, args.new, args.names)


if __name__ == "__main__":
    sys.exit(main())
