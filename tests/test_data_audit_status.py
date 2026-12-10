"""The nightly data audit's result on /health (backup_status.audit_status).

The audit runs in the db-backup sidecar after each snapshot and writes
last.json; this is how its result reaches /health → the watchdog → a human.
A result that can't be read, an audit that crashed, or one that stopped
running must never read as "all good".
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "rollCall"))


class TestAuditStatus(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def _status(self, data=None, age_hours=0, raw=None):
        import backup_status
        path = os.path.join(self.dir, "last.json")
        if data is not None or raw is not None:
            with open(path, "w") as fh:
                fh.write(raw if raw is not None else json.dumps(data))
            old = time.time() - age_hours * 3600
            os.utime(path, (old, old))
        with patch.dict(os.environ, {"AUDIT_STATE_DIR": self.dir}):
            return backup_status.audit_status()

    def test_never_run_is_not_a_fault(self):
        self.assertEqual(self._status()["status"], "NA")

    def test_clean_run(self):
        s = self._status({"status": "OK", "problems": 0, "at": "2026-12-10T00:00:00Z"}, age_hours=3)
        self.assertEqual((s["status"], s["label"]), ("OK", "ok(3h)"))

    def test_problems_are_counted_and_sampled(self):
        s = self._status({"status": "FAIL", "problems": 4, "sample": ["chat 1: [money] x"] * 12})
        self.assertEqual((s["status"], s["label"], s["problems"]), ("FAIL", "FAIL(4)", 4))
        self.assertEqual(len(s["sample"]), 10)

    def test_an_audit_that_could_not_run_is_an_error(self):
        self.assertEqual(self._status({"status": "ERROR"})["status"], "ERROR")

    def test_unknown_or_missing_status_is_an_error_not_ok(self):
        self.assertEqual(self._status({"problems": 0})["status"], "ERROR")

    def test_an_old_clean_result_is_stale(self):
        """The audit (or the backup it rides on) stopped: yesterday's OK
        must not keep saying OK for a week."""
        self.assertEqual(self._status({"status": "OK"}, age_hours=72)["status"], "STALE")

    def test_malformed_fields_are_an_error_never_an_exception(self):
        """audit_status runs inside the health server: raising there is a 500
        and Docker restarts a healthy bot."""
        self.assertEqual(self._status({"status": "FAIL", "problems": "n/a"})["status"], "ERROR")
        s = self._status({"status": "OK", "problems": 0, "sample": "oops"})
        self.assertEqual((s["status"], s["sample"]), ("OK", []))
        self.assertEqual(self._status({"status": "WEIRD"})["status"], "ERROR")

    def test_an_old_failure_is_stale_too(self):
        self.assertEqual(self._status({"status": "FAIL", "problems": 2}, age_hours=72)["status"], "STALE")

    def test_a_corrupt_file_is_an_error_not_silence(self):
        self.assertEqual(self._status(raw="{not json")["status"], "ERROR")
        self.assertEqual(self._status(raw="[]")["status"], "ERROR")


if __name__ == "__main__":
    unittest.main()
