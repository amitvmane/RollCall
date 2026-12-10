"""
Ratchet: nothing people see may be read from the user_stats / proxy_stats
counters — every number comes from game history.

Why: the counters began mid-life (tap tallies from Jan 2026, total_rollcalls
from 2026-06-03). On 2026-12-10 prod showed "Played 53 of 111, Voted in 43 of
111": Played read the games, Voted in read a counter. The leaderboard and
portal started FROM user_stats, so members whose games predate it were
missing, and the portal's "upcoming games" used it to decide which groups were
yours. Every one of those passed tests, because on fresh test data a counter
and history always agree.

The counters are still WRITTEN (cheap, harmless). Reading one is allowed only
in the functions below, each for a number history cannot give. Adding a read
anywhere else fails here: read from game rows instead (db.get_user_game_breakdown,
db.get_streaks_for, db._user_played_sql / _user_voted_sql).
"""
import ast
import os
import re
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..", "rollCall")

# (file, function) -> the one counter column it may read, and why.
ALLOWED = {
    ("db.py", "get_waitlist_promotions"): "total_waiting_to_in",   # history doesn't record promotions
    ("db.py", "get_group_attendance_totals"): "total_waiting_to_in",  # the group's sum of the same
    # Maintenance, not display: finding ids/groups a person touched, and
    # carrying their counter rows along in an account merge.
    ("services/account_merge.py", "affected_chats"): None,
    ("services/account_merge.py", "_merge_rows"): "*",
    ("services/principals.py", "backfill_from_telegram"): None,
}
COUNTER_COLUMNS = {"total_in", "total_out", "total_maybe", "total_rollcalls", "total_waiting_to_in",
                   "total_response_seconds", "best_streak", "current_streak", "updated_at", "created_at"}
READ = re.compile(r"\b(FROM|JOIN)\s+(user_stats|proxy_stats)\b", re.I)


def _strings(node):
    """Every string constant inside a node, f-string parts included."""
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            yield n.value


def counter_reads():
    """[(file, function, sql)] for every SQL string that reads a counter table."""
    found = []
    for dirpath, _dirs, files in os.walk(ROOT):
        if "__pycache__" in dirpath:
            continue
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, ROOT)
            tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
            funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            owner = {}
            for f in funcs:                                  # innermost function wins
                for n in ast.walk(f):
                    if n not in owner or owner[n].lineno < f.lineno:
                        owner[n] = f
            for n in ast.walk(tree):
                if isinstance(n, ast.Constant) and isinstance(n.value, str) and READ.search(n.value):
                    # Schema text (CREATE TABLE ... / comments) isn't a read.
                    if re.search(r"CREATE\s+(TABLE|INDEX)", n.value, re.I):
                        continue
                    fn = owner.get(n)
                    found.append((rel, fn.name if fn else "<module>", n.value))
    return found


class TestNoCounterReads(unittest.TestCase):

    def test_only_allowed_functions_read_the_counters(self):
        bad = [(f, fn) for f, fn, _sql in counter_reads() if (f, fn) not in ALLOWED]
        self.assertEqual(bad, [], "These read user_stats/proxy_stats counters, which began "
                                  "mid-2026 and disagree with game history for older members. "
                                  "Count from the game rows instead (see this test's docstring).")

    def test_allowed_functions_read_only_their_column(self):
        for f, fn, sql in counter_reads():
            if (f, fn) not in ALLOWED or ALLOWED[(f, fn)] == "*":
                continue
            allowed = ALLOWED[(f, fn)]
            named = {c for c in COUNTER_COLUMNS if re.search(rf"\b{c}\b", sql)}
            self.assertEqual(named - {allowed}, set(),
                             f"{f}:{fn} reads {named} — only {allowed or 'ids, no counter'} may be read")

    def test_the_scan_finds_reads(self):
        """Guard the guard: if the scan stops seeing the allowed reads, it
        would pass anything."""
        seen = {(f, fn) for f, fn, _ in counter_reads()}
        self.assertEqual(seen, set(ALLOWED))

    def test_the_scan_catches_the_2026_12_10_shape(self):
        code = ('def get_voted(chat_id, uid):\n'
                '    cur.execute(f"SELECT total_rollcalls FROM user_stats WHERE chat_id = {ph}")\n')
        tree = ast.parse(code)
        self.assertTrue(any(READ.search(s) for s in _strings(tree)))


if __name__ == "__main__":
    unittest.main()
