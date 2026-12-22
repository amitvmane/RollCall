"""
Year-in-review dry run: exactly what each group will be sent on 1 Jan, and
whether the numbers in it are right — on a COPY of a backup, sending nothing.

    python scripts/year_review_preview.py /path/to/rollcall-backup.db[.gz]
    make year-review-preview                         (on the server: newest snapshot)
    python scripts/year_review_preview.py snap.db.gz --year 2026 --chat -100123
    python scripts/year_review_preview.py snap.db.gz --text   # print every post in full

For every group the 1 Jan job would look at (periodic_jobs._monthly_digests:
a rollcall created in the 400 days before 1 Jan) it says what will happen —
POST, or SKIP and why (shh mode, already stamped for that year, fewer than 2
games) — and checks the post against an independent recount from the raw
game rows:
  - the number of games played that year (filed by the local day played:
    set time, else opened, else closed; cancelled games excluded);
  - each member's games played (IN and not a no-show, under their own id or
    a guest name merged into them), one per game;
  - the post fits Telegram (split by send_long past 4096 characters: noted).
Groups and members are named by id unless --names is given; --text prints
the posts as sent, names included (the copy never leaves this machine).

Exit: 0 every check agrees, 1 a mismatch, 2 the dry run could not run.
"""
import argparse
import datetime as _dt
import os
import shutil
import sys
import tempfile
import traceback

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

TELEGRAM_LIMIT = 4096


def _day(row: dict, group_tz):
    """The local day a game was played — written here again, on purpose,
    rather than imported, so the recount doesn't share review.game_day's
    mistakes: set time (naive = group local), else opened, else closed (UTC)."""
    import pytz

    def parse(v):
        if v in (None, ""):
            return None
        if isinstance(v, _dt.datetime):
            return v
        try:
            return _dt.datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
        except ValueError:
            return None

    try:
        tz = pytz.timezone(row["timezone"]) if row.get("timezone") else group_tz
    except Exception:
        tz = group_tz
    fd = parse(row.get("finalize_date"))
    if fd is not None:
        return (fd.astimezone(tz) if fd.tzinfo else fd).date()
    for k in ("created_at", "ended_at"):
        w = parse(row.get(k))
        if w is not None:
            if w.tzinfo is None:
                w = w.replace(tzinfo=_dt.timezone.utc)
            return w.astimezone(tz).date()
    return None


def recount(chat_id: int, year: int) -> dict:
    """{games: set(ids), members: {user_id: played}} straight from the rows."""
    import pytz
    import db
    ph = db.ph()
    f = "FALSE" if db.db_type == "postgresql" else "0"
    completed = f"r.is_active = {f} AND COALESCE(r.is_cancelled, {f}) = {f}"

    def rows(sql, *args):
        with db._cursor() as cur:
            cur.execute(sql, args)
            return [dict(r) for r in cur.fetchall()]

    chat = rows(f"SELECT timezone FROM chats WHERE chat_id = {ph}", chat_id)
    try:
        group_tz = pytz.timezone((chat[0].get("timezone") if chat else None) or "Asia/Kolkata")
    except Exception:
        group_tz = pytz.timezone("Asia/Kolkata")
    games = {r["id"] for r in rows(
        f"SELECT r.id, r.finalize_date, r.created_at, r.ended_at, r.timezone FROM rollcalls r "
        f"WHERE r.chat_id = {ph} AND {completed}", chat_id)
        if (d := _day(r, group_tz)) is not None and d.year == year}

    played: dict = {}
    for r in rows(
            f"""SELECT u.user_id, u.rollcall_id FROM users u JOIN rollcalls r ON r.id = u.rollcall_id
                WHERE r.chat_id = {ph} AND {completed} AND u.status = 'in'
                  AND NOT EXISTS (SELECT 1 FROM ghost_events g
                                  WHERE g.rollcall_id = r.id AND g.user_id = u.user_id)""",
            chat_id):
        if r["rollcall_id"] in games:
            played.setdefault(int(r["user_id"]), set()).add(r["rollcall_id"])
    aliases = rows(
        f"""SELECT canonical_user_id, alias_proxy_name FROM identity_links
            WHERE chat_id = {ph} AND status = 'linked' AND canonical_user_id IS NOT NULL
              AND alias_proxy_name IS NOT NULL""", chat_id)
    if aliases:
        to_member = {a["alias_proxy_name"].lower(): int(a["canonical_user_id"]) for a in aliases}
        for r in rows(
                f"""SELECT p.name, p.rollcall_id FROM proxy_users p JOIN rollcalls r ON r.id = p.rollcall_id
                    WHERE r.chat_id = {ph} AND {completed} AND p.status = 'in'
                      AND NOT EXISTS (SELECT 1 FROM ghost_events g WHERE g.rollcall_id = r.id
                                      AND g.user_id IS NULL AND LOWER(g.proxy_name) = LOWER(p.name))""",
                chat_id):
            uid = to_member.get((r["name"] or "").lower())
            if uid is not None and r["rollcall_id"] in games:
                played.setdefault(uid, set()).add(r["rollcall_id"])
    return {"games": games, "members": {u: len(g) for u, g in played.items()}}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    ap.add_argument("db", help="SQLite backup file (read via a temporary copy)")
    ap.add_argument("--year", type=int, help="the year reviewed (default: the one the next 1 Jan post covers)")
    ap.add_argument("--chat", type=int, help="only this chat id")
    ap.add_argument("--text", action="store_true", help="print every post in full")
    ap.add_argument("--names", action="store_true", help="print names instead of ids")
    args = ap.parse_args()

    # Default: the year the next 1 Jan post reviews. In January that is the
    # year just ended (the post goes out on the 1st, caught up to the 3rd).
    today = _dt.date.today()
    year = args.year or (today.year - 1 if today.month == 1 else today.year)
    post_day = _dt.date(year + 1, 1, 1)
    # The same safe copy the audit uses — loaded under its own name: the app
    # has a rollCall/data_audit.py too, and the two must not shadow each other.
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_audit_script", os.path.join(ROOT, "scripts", "data_audit.py"))
    audit_script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit_script)
    _copy = audit_script._copy

    src = os.path.abspath(args.db)
    tmpdir = tempfile.mkdtemp(prefix="year_review_")
    work = os.path.join(tmpdir, "copy.db")
    try:
        _copy(src, work)
        os.environ["DATABASE_URL"] = "sqlite:///" + work
        os.environ.setdefault("TELEGRAM_TOKEN", "999999:year_review_dummy")
        os.environ.pop("MEMORY_MODE", None)
        sys.path.insert(0, os.path.join(ROOT, "rollCall"))
        import logging
        logging.disable(logging.WARNING)
        import db
        db.init_db()
        from rollcall_manager import manager
        from services import review as review_svc

        # Who the 1 Jan job will look at: a rollcall created in the 400 days
        # before it runs (09:00 on the 1st, the earliest it posts).
        since = (_dt.datetime(post_day.year, 1, 1, tzinfo=_dt.timezone.utc)
                 - _dt.timedelta(days=400)).strftime("%Y-%m-%d %H:%M:%S")
        chats = sorted(db.get_active_group_chat_ids(since))
        if args.chat:
            chats = [c for c in chats if c == args.chat]

        print(f"Year in review {year} — dry run on {os.path.basename(src)} "
              f"(posts from 09:00 on 1 Jan {year + 1}, local time; nothing is sent)\n")
        problems, posts, skips = [], 0, 0
        for chat_id in chats:
            row = db.get_or_create_chat(chat_id) or {}
            name = row.get("group_name") or "Our Group"
            label = name if args.names else f"chat {chat_id}"
            r = review_svc.year_review(chat_id, year, now=post_day)
            body = review_svc.text(r, name) if r["game_count"] >= 2 else None
            stamped = db.get_system_config(f"yearly_review:{chat_id}") == str(year)
            quiet = manager.get_shh_mode(chat_id)
            why = ("shh mode" if quiet else "already stamped as posted for this year" if stamped
                   else f"{r['game_count']} game(s) — fewer than 2" if body is None else None)

            found = []
            ind = recount(chat_id, year)
            if r["game_count"] != len(ind["games"]):
                found.append(f"games: review {r['game_count']}, recount {len(ind['games'])}")
            review_members = {p["key"][1]: p["played"] for p in r["people"] if p["kind"] == "real"}
            for uid in set(review_members) | set(ind["members"]):
                a, b = review_members.get(uid, 0), ind["members"].get(uid, 0)
                if a != b:
                    who = next((p["name"] for p in r["people"] if p["key"] == ("real", uid)), None)
                    found.append(f"member {who if args.names and who else uid}: "
                                 f"review {a} played, recount {b}")
            if any(p["played"] > r["game_count"] for p in r["people"]):
                found.append("someone played more games than the group had")

            if why:
                skips += 1
                print(f"[SKIP] {label}: {why}")
            else:
                posts += 1
                size = len(body)
                split = f", sent in {-(-size // TELEGRAM_LIMIT)} parts" if size > TELEGRAM_LIMIT else ""
                print(f"[POST] {label}: {r['game_count']} games, {r['players']} players, "
                      f"avg {r['avg_players']}, {size} characters{split}"
                      + (f", counted from {r['start']}" if r["from_record"] else ""))
            for line in found:
                print(f"       ✗ {line}")
            problems += [f"{label}: {line}" for line in found]
            if args.text and body:
                print("\n" + "\n".join("       │ " + ln for ln in body.splitlines()) + "\n")

        print(f"\n{len(chats)} group(s): {posts} will get the review, {skips} skipped, "
              f"{len(problems)} mismatch(es).")
        code = 1 if problems else 0
    except Exception as e:                       # noqa: BLE001
        traceback.print_exc()
        print(f"\nThe dry run could not run: {type(e).__name__}: {e}")
        code = 2
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
