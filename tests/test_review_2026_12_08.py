"""
Review 2026-12-08 (follow-up to 2026-12-07):

- chat_outbox.debounce never runs two redraws of one key at once: a call
  while fn runs marks it dirty and it runs once more AFTER fn finishes (an
  older picture finishing last left the chat on stale content). A failed run
  still re-runs if changes came in meanwhile.
- The daily vote-log prune waits out the first minutes after a boot, counts
  the day done only when it worked, and retries a failure an hour later.
"""
import asyncio
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "rollCall"))


class TestDebounceNoOverlap(unittest.TestCase):
    def test_call_during_run_waits_for_it_then_runs_once_more(self):
        import chat_outbox
        state = {"v": 0, "running": 0, "max": 0, "seen": []}
        release = asyncio.Event

        async def go():
            gate = release()

            async def fn():
                state["running"] += 1
                state["max"] = max(state["max"], state["running"])
                seen = state["v"]
                if not state["seen"]:
                    await gate.wait()          # the first run is slow (paced edit)
                state["seen"].append(seen)
                state["running"] -= 1

            chat_outbox.debounce(("o", 1), fn, 0.01)
            await asyncio.sleep(0.05)          # first run started, blocked
            state["v"] = 1
            chat_outbox.debounce(("o", 1), fn, 0.01)   # a change mid-run
            state["v"] = 2
            chat_outbox.debounce(("o", 1), fn, 0.01)   # and another
            await asyncio.sleep(0.05)
            self.assertEqual(state["running"], 1, "no second run while the first is going")
            gate.set()
            await chat_outbox.drain()
            self.assertEqual(state["max"], 1, "two runs overlapped")
            self.assertEqual(state["seen"], [0, 2], "exactly one more run, with the latest state")
            self.assertNotIn(("o", 1), chat_outbox._debounced)

        asyncio.run(go())

    def test_failed_run_still_reruns_when_dirty(self):
        import chat_outbox
        runs = []

        async def go():
            async def fn():
                runs.append(1)
                if len(runs) == 1:
                    chat_outbox.debounce(("o", 2), fn, 0.01)   # a change lands mid-run
                    raise RuntimeError("telegram said no")

            with self.assertLogs(level="ERROR"):
                chat_outbox.debounce(("o", 2), fn, 0.01)
                await chat_outbox.drain()
            self.assertEqual(len(runs), 2)

        asyncio.run(go())


class TestVoteLogPruneRetry(unittest.TestCase):
    def setUp(self):
        import periodic_jobs
        self.pj = periodic_jobs
        periodic_jobs._vote_log_pruned_on = None
        periodic_jobs._vote_log_retry_at = 0.0

    def test_not_in_the_first_minutes_after_boot(self):
        with patch("db.prune_vote_log") as prune, patch("periodic_jobs.time.monotonic", return_value=1000.0):
            self.pj._prune_vote_log_daily()
            self.assertEqual(prune.call_count, 0, "ran on the boot tick")
        with patch("db.prune_vote_log") as prune, \
                patch("periodic_jobs.time.monotonic", return_value=1000.0 + self.pj.VOTE_LOG_BOOT_DELAY):
            self.pj._prune_vote_log_daily()
            self.assertEqual(prune.call_count, 1)

    def test_failure_is_retried_an_hour_later_not_tomorrow(self):
        self.pj._vote_log_retry_at = 1.0
        with patch("db.prune_vote_log", side_effect=RuntimeError("database is locked")) as prune, \
                patch("periodic_jobs.time.monotonic", return_value=5000.0), self.assertLogs(level="ERROR"):
            self.pj._prune_vote_log_daily()
        self.assertEqual(prune.call_count, 1)
        self.assertIsNone(self.pj._vote_log_pruned_on, "a failed prune counted the day as done")
        with patch("db.prune_vote_log") as prune, patch("periodic_jobs.time.monotonic", return_value=5060.0):
            self.pj._prune_vote_log_daily()
            self.assertEqual(prune.call_count, 0, "retried at once, every tick")
        with patch("db.prune_vote_log") as prune, \
                patch("periodic_jobs.time.monotonic", return_value=5000.0 + self.pj.VOTE_LOG_RETRY):
            self.pj._prune_vote_log_daily()
            self.assertEqual(prune.call_count, 1)
        self.assertIsNotNone(self.pj._vote_log_pruned_on)


if __name__ == "__main__":
    unittest.main()
