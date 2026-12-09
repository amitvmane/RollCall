"""
UX review 2026-12-09: the web page under a shared IP.

Web visitors send no bearer token, so everyone behind one address (venue
Wi-Fi, mobile carrier NAT) shared one 60/min bucket; a signed-in member's
page load alone is ~15 calls. A validly SIGNED identity token now gets its
own bucket; a forged or random one does not (it would otherwise buy a fresh
bucket per request).
"""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "rollCall"))


def setUpModule():
    os.environ.setdefault("IDENTITY_SECRET", "test-secret-for-rate-limit-buckets")


def _req(headers=None, ip="203.0.113.7"):
    return SimpleNamespace(headers=headers or {}, client=SimpleNamespace(host=ip))


class TestIdentityBucket(unittest.TestCase):
    def test_two_signed_in_people_on_one_ip_get_separate_buckets(self):
        from api.identity import issue_identity_token
        from api.rate_limit import _bucket_key
        a = _bucket_key(_req({"X-Identity-Token": issue_identity_token(200)}))
        b = _bucket_key(_req({"X-Identity-Token": issue_identity_token(300)}))
        self.assertEqual(a, "user:200")
        self.assertEqual(b, "user:300")

    def test_forged_or_garbage_token_stays_on_the_ip_bucket(self):
        from api.identity import issue_identity_token
        from api.rate_limit import _bucket_key
        good = issue_identity_token(200)
        uid, exp, sig = good.split(".")
        forged = f"999.{exp}.{sig}"
        for bad in (forged, "1.2.3", "nonsense", good[:-2] + "00"):
            self.assertEqual(_bucket_key(_req({"X-Identity-Token": bad})), "ip:203.0.113.7", bad)

    def test_no_token_is_the_ip_bucket(self):
        from api.rate_limit import _bucket_key
        self.assertEqual(_bucket_key(_req()), "ip:203.0.113.7")


if __name__ == "__main__":
    unittest.main()
