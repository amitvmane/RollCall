#!/usr/bin/env python3
"""
Put a group's dues back from its dues record file (services/dues_record): the
CSV the bot keeps in the group's chat, in the backup folder and in the weekly
email.

    python scripts/restore_dues_record.py dues-record-2027-01-04.csv           # says what it would add
    python scripts/restore_dues_record.py dues-record-2027-01-04.csv --apply   # adds it

Works on a new, empty database and on one restored from an older backup (it
adds only the entries that are missing). Nothing is ever changed or removed.
Stop the bot first, and back up the database it points at (DATABASE_URL).
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "rollCall"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Put a group's dues back from its dues record file.")
    ap.add_argument("file")
    ap.add_argument("--apply", action="store_true", help="write it (without this, only says what it would do)")
    args = ap.parse_args(argv)
    import db
    from exceptions import incorrectParameter
    from services import dues_record
    db.init_db()
    with open(args.file, encoding="utf-8-sig", newline="") as f:
        text = f.read()
    try:
        chat_id = dues_record.parse(text)["about"]["chat_id"]
        r = dues_record.restore(chat_id, text, apply=args.apply)
    except incorrectParameter as e:
        print(f"Not restored: {e}")
        return 2
    print(f"Group {chat_id}: {'added' if r['applied'] else 'would add'} {r['dues']} dues entries, "
          f"{r['fund']} fund entries, {r['games']} settled games.")
    if r["unlinked"]:
        print(f"{r['unlinked']} of them are for games this database doesn't have: the balances count them, "
              "without a game behind them.")
    if r["extra"]:
        print(f"This database also has {r['extra']} dues entries the record doesn't: kept, so balances may differ.")
    elif r["wrong"]:
        print("These balances differ from the record (names merged or renamed since?): " + ", ".join(r["wrong"]))
    else:
        print("Every balance comes out exactly as in the record.")
    if not r["applied"]:
        print("Nothing written yet. Run it again with --apply.")
    elif not db.get_or_create_chat(chat_id).get("dues_enabled"):
        print("Now send /enable_dues in the group.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
