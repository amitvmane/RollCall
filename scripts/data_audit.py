"""
Data audit: check every group's numbers in a real database — stats, money,
open rollcalls and teams, owners — against each other and against the ledger
as it was at the last audit. Evidence, not a promise.

    python scripts/data_audit.py /path/to/rollcall-backup.db   (or .db.gz)
    make data-audit                                            (on the server: newest snapshot)
    python scripts/data_audit.py backup.db --chat -100123      # one group
    python scripts/data_audit.py backup.db --only stats        # one kind of check
    python scripts/data_audit.py backup.db --names             # show names (local use)
    python scripts/data_audit.py snap.db.gz --state-dir DIR    # nightly: record the result

Works on a COPY: the file is copied (or un-gzipped) to a temp folder first (the
app migrates the schema on open, as prod does on boot), so the backup itself is
never written. Nothing leaves this machine. Members are named by id unless
--names is given.

With --state-dir (the db-backup sidecar passes it after every snapshot) it also
  - writes DIR/last.json: {at, snapshot, status OK|FAIL|ERROR, problems, sample}
    which /health reads (audit=…) and the watchdog alerts on;
  - keeps DIR/ledger.json, a digest per row of dues_entries / fund_transactions,
    and reports any row that changed or vanished since the previous run —
    both tables are append-only, so that must never happen.

Exit: 0 all good, 1 problems found, 2 the audit itself could not run.
The checks themselves live in rollCall/data_audit.py (shared with the CI test).
"""
import argparse
import datetime as _dt
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import traceback

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _copy(src: str, work: str) -> None:
    if src.endswith(".gz"):                     # a db-backup snapshot
        import gzip
        with gzip.open(src, "rb") as fin, open(work, "wb") as fout:
            shutil.copyfileobj(fin, fout)
    else:
        # SQLite's own backup, read-only: a plain file copy would miss
        # whatever still sits in the -wal file next to a live database.
        with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as s, sqlite3.connect(work) as d:
            s.backup(d)
    with sqlite3.connect(work) as probe:       # a real RollCall SQLite file?
        probe.execute("SELECT 1 FROM rollcalls LIMIT 1")
        bad = probe.execute("PRAGMA quick_check").fetchone()[0]
    if bad != "ok":
        raise RuntimeError(f"SQLite quick_check on the snapshot: {bad}")


def _write_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    ap.add_argument("db", help="SQLite backup file (read via a temporary copy)")
    ap.add_argument("--chat", type=int, help="only this chat id")
    ap.add_argument("--only", action="append", choices=["stats", "money", "rollcalls", "admins"],
                    help="only this kind of check (repeatable)")
    ap.add_argument("--names", action="store_true", help="print names instead of ids")
    ap.add_argument("--state-dir", help="record the result (last.json) and the ledger digests here")
    ap.add_argument("--quiet", action="store_true", help="print only groups with problems")
    args = ap.parse_args()

    src = os.path.abspath(args.db)
    tmpdir = tempfile.mkdtemp(prefix="data_audit_")
    work = os.path.join(tmpdir, "copy.db")
    started = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state = {"at": started, "snapshot": os.path.basename(src)}
    try:
        _copy(src, work)
        os.environ["DATABASE_URL"] = "sqlite:///" + work
        os.environ.setdefault("TELEGRAM_TOKEN", "999999:data_audit_dummy")
        os.environ.pop("MEMORY_MODE", None)
        sys.path.insert(0, os.path.join(ROOT, "rollCall"))
        import logging
        logging.disable(logging.WARNING)
        import db
        db.init_db()
        import data_audit

        only = tuple(args.only) if args.only else data_audit.CHECKS
        chats = data_audit.audited_chats()
        if args.chat:
            chats = [c for c in chats if c == args.chat]

        problems: list[str] = []
        for chat in chats:
            found = data_audit.run_chat(chat, names=args.names, only=only)
            lines = [f"[{kind}] {p}" for kind, ps in found.items() for p in ps]
            if lines or not args.quiet:
                print(f"[{'OK ' if not lines else 'FAIL'}] chat {chat}"
                      + ("" if not lines else f" — {len(lines)} problem(s)"))
            for line in lines[:25]:
                print("       " + line)
            if len(lines) > 25:
                print(f"       … and {len(lines) - 25} more")
            problems += [f"chat {chat}: {line}" for line in lines]

        if args.state_dir and not args.chat and not args.only:
            os.makedirs(args.state_dir, exist_ok=True)
            ledger_path = os.path.join(args.state_dir, "ledger.json")
            now_ledger = data_audit.ledger_fingerprint()
            if os.path.exists(ledger_path):
                with open(ledger_path) as fh:
                    before = json.load(fh)
                for line in data_audit.ledger_changes(before.get("rows") or {}, now_ledger):
                    print(f"[FAIL] ledger — {line} (previous audit {before.get('at', '?')})")
                    problems.append(f"ledger: {line}")
            # Keep the previous fingerprint when this run found changes, so
            # tomorrow still reports them instead of accepting them as normal.
            if not any(p.startswith("ledger:") for p in problems):
                _write_json(ledger_path, {"at": started, "snapshot": state["snapshot"],
                                          "rows": now_ledger})

        print(f"\n{len(chats)} group(s) checked, {len(problems)} problem(s).")
        state.update(status="FAIL" if problems else "OK", problems=len(problems),
                     groups=len(chats), sample=problems[:10])
        code = 1 if problems else 0
    except Exception as e:                       # noqa: BLE001
        traceback.print_exc()
        print(f"\nThe audit could not run: {type(e).__name__}: {e}")
        state.update(status="ERROR", problems=0, groups=0,
                     sample=[f"{type(e).__name__}: {e}"[:300]])
        code = 2
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    if args.state_dir and not args.chat and not args.only:
        try:
            os.makedirs(args.state_dir, exist_ok=True)
            _write_json(os.path.join(args.state_dir, "last.json"), state)
        except OSError as e:
            print(f"could not record the result in {args.state_dir}: {e}")
            return 2
    return code


if __name__ == "__main__":
    sys.exit(main())
