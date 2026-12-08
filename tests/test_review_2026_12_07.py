"""
Review 2026-12-07: chat edit volume while arranging teams, and the daily
vote-log prune.

- chat_outbox.debounce folds a burst of calls into ONE run after the delay
  (a /lineup pic is a re-uploaded picture; it used to be redrawn on every
  drag), and a call after the run started schedules another, so the last
  change is never lost.
- periodic_jobs._prune_vote_log_daily runs once per UTC day on whichever
  tick comes first; it used to need a tick in exactly 03:05 UTC.
"""
import asyncio
import os
import sys
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "rollCall"))


class TestDebounce(unittest.TestCase):
    def test_burst_runs_once_after_delay_and_later_call_runs_again(self):
        import chat_outbox
        runs = []

        async def fn():
            runs.append(1)

        async def go():
            for _ in range(5):
                chat_outbox.debounce(("t", 1), fn, 0.05)
            self.assertEqual(runs, [], "must not run before the delay")
            await chat_outbox.drain()
            self.assertEqual(runs, [1], "a burst of 5 calls runs once")
            chat_outbox.debounce(("t", 1), fn, 0.01)
            await chat_outbox.drain()
            self.assertEqual(runs, [1, 1], "a call after the run schedules another")

        asyncio.run(go())

    def test_failure_is_logged_not_raised_and_key_released(self):
        import chat_outbox

        async def boom():
            raise RuntimeError("x")

        async def go():
            with self.assertLogs(level="ERROR"):
                chat_outbox.debounce(("t", 2), boom, 0.01)
                await chat_outbox.drain()
                await asyncio.sleep(0)
            self.assertNotIn(("t", 2), chat_outbox._debounced)

        asyncio.run(go())


class TestVoteLogPruneDaily(unittest.TestCase):
    def test_runs_once_a_day_at_any_minute(self):
        import periodic_jobs
        periodic_jobs._vote_log_pruned_on = None
        periodic_jobs._vote_log_retry_at = 1.0       # past the boot delay
        with patch("db.prune_vote_log") as prune:
            periodic_jobs._prune_vote_log_daily()     # whatever minute this is
            periodic_jobs._prune_vote_log_daily()
            self.assertEqual(prune.call_count, 1)
            periodic_jobs._vote_log_pruned_on = datetime(2000, 1, 1, tzinfo=timezone.utc).date()
            periodic_jobs._prune_vote_log_daily()     # a new day
            self.assertEqual(prune.call_count, 2)


if __name__ == "__main__":
    unittest.main()
