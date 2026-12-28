"""
Permanent guest ids: would anyone's numbers change? Checked on a COPY of a
backup; the backup and the live bot are never touched.

    sh scripts/guest_ids_check.sh                    (on the server: newest snapshot)
    python scripts/guest_ids_check.py snap.db.gz [--chat -100123] [--quiet]

Gives every guest an id on the copy (rollCall/services/guest_ids.py), counts
every stat, balance and yearly review again through the ids alone, and lists
each number that differs from what the group sees today. Then it lists the
guests only the owner can place: each "+1", one name with different notes, and
names that look alike. The
names are printed; nothing leaves this machine.

Exit: 0 every number agrees, 1 some don't, 2 the check could not run.
"""
import argparse
import os
import shutil
import sys
import tempfile
import traceback

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from data_audit import _copy  # noqa: E402  (this folder's script, before rollCall/ is on the path)


def main() -> int:
    ap = argparse.ArgumentParser(description="Check permanent guest ids against today's numbers, on a copy.")
    ap.add_argument("db")
    ap.add_argument("--chat", type=int)
    ap.add_argument("--quiet", action="store_true", help="only the result, not the unclear guests")
    args = ap.parse_args()
    tmp = tempfile.mkdtemp(prefix="guest_ids_")
    try:
        work = os.path.join(tmp, "copy.db")
        _copy(os.path.abspath(args.db), work)
        os.environ["DATABASE_URL"] = "sqlite:///" + work
        os.environ.setdefault("TELEGRAM_TOKEN", "999999:guest_ids_dummy")
        os.environ.pop("MEMORY_MODE", None)
        sys.modules.pop("data_audit", None)              # rollCall/ has a module of that name too
        sys.path.insert(0, os.path.join(ROOT, "rollCall"))
        import logging
        logging.disable(logging.WARNING)
        import data_audit
        import db
        db.init_db()
        from services import guest_ids

        chats = [c for c in data_audit.audited_chats() if args.chat in (None, c)]
        ledger = data_audit.ledger_fingerprint()
        bad = numbers = 0
        for chat in chats:
            guests = guest_ids.build(chat)
            r = guest_ids.compare(chat)
            bad += len(r["problems"])
            numbers += r["numbers"]
            print(f"[{'FAIL' if r['problems'] else 'OK  '}] {db.get_or_create_chat(chat).get('group_name') or chat}: "
                  f"{guests} guests, {r['people']} people, {r['numbers']} numbers compared"
                  + (f", {len(r['problems'])} differ" if r["problems"] else ""))
            for line in r["problems"][:40]:
                print("         " + line)
            if len(r["problems"]) > 40:
                print(f"         … and {len(r['problems']) - 40} more")
        if data_audit.ledger_changes(ledger, data_audit.ledger_fingerprint()):
            bad += 1
            print("[FAIL] the money ledger changed while filing the ids")
        print(f"\n{'✅ Every number is the same with ids' if not bad else f'❌ {bad} difference(s)'}"
              f" ({numbers} compared, {len(chats)} group(s)).")

        if not args.quiet:
            for chat in chats:
                u = guest_ids.unclear(chat)
                if not any(u.values()):
                    continue
                print(f"\nFor you to decide — {db.get_or_create_chat(chat).get('group_name') or chat}")
                if u["stand_ins"]:
                    print(f"  Who was this? ({len(u['stand_ins'])})")
                    for s in u["stand_ins"]:
                        print(f"    {s['day']}  {s['title']}: {s['name']}"
                              + (f", note \"{s['note']}\"" if s["note"] else "")
                              + (f", added by {s['added_by']}" if s["added_by"] else ""))
                if u["noted"]:
                    print(f"  One name, different notes: one person or more? ({len(u['noted'])})")
                    for name, notes in u["noted"]:
                        print(f"    {name}: " + ", ".join(f"\"{t}\" ×{n}" for t, n in notes.items()))
                if u["alike"]:
                    print(f"  Same person or two? ({len(u['alike'])})")
                    for a, b in u["alike"]:
                        print(f"    {a}  /  {b}")
        return 1 if bad else 0
    except Exception as e:                       # noqa: BLE001
        traceback.print_exc()
        print(f"\nThe check could not run: {type(e).__name__}: {e}")
        return 2
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
