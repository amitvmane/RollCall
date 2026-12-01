"""Whole-repo review 2026-12-01: /buzz text escaped, over-long fields refused,
a bad stored timezone never breaks the panel."""
from types import SimpleNamespace
from datetime import datetime

from helpers import IntegrationBase, ADMIN_USER, CHAT_ID


class TestReview(IntegrationBase):


    async def test_caps_on_every_setter(self):
        from services import settings as s, rollcalls as r
        from exceptions import incorrectParameter
        await self.start_rc("Game")
        with self.assertRaises(incorrectParameter):
            s.set_location(CHAT_ID, "x" * 301, ADMIN_USER["id"], "A")
        with self.assertRaises(incorrectParameter):
            r.set_title(CHAT_ID, 0, "t" * 201, ADMIN_USER["id"], "A")
        with self.assertRaises(incorrectParameter):
            s.set_event_fee(CHAT_ID, "1200 " + "y" * 100, ADMIN_USER["id"], "A")
        with self.assertRaises(incorrectParameter):
            await r.start_rollcall(CHAT_ID, "z" * 201, ADMIN_USER["id"], "A")
        s.set_location(CHAT_ID, "Turf 7, Baner", ADMIN_USER["id"], "A")   # normal still fine
        self.assertEqual(self.rc().location, "Turf 7, Baner")

    def test_bad_stored_timezone_falls_back(self):
        from services.common import rollcall_details_text
        rc = SimpleNamespace(finalizeDate=datetime(2026, 12, 5, 18, 0), timezone="Not/AZone",
                             location=None, event_fee=None, inListLimit=None, inList=[], waitList=[])
        self.assertIn("🗓", rollcall_details_text(rc))

    async def test_buzz_message_with_underscore_is_escaped(self):
        from handlers.lists import buzz_command as buzz
        from mock_helpers import get_mock_bot
        import db
        db.upsert_chat_member(CHAT_ID, 4242, "Ravi", "ravi_k")
        await self.start_rc("Game")
        get_mock_bot().send_message.reset_mock()
        await buzz(self.msg("/buzz bring own_bat", ADMIN_USER))
        texts = self.sent_texts()
        self.assertTrue(any("own\\_bat" in t for t in texts), texts)


class TestNominatimSpacing(IntegrationBase):

    async def test_two_lookups_at_once_are_spaced(self):
        import asyncio, time
        from unittest.mock import patch
        from services import weather
        calls = []

        async def fake(url, params):
            calls.append(time.monotonic())
            return []
        weather._nominatim_last = time.monotonic()   # a lookup just happened
        with patch.object(weather, "_fetch_json", fake), patch.object(weather, "_NOMINATIM_GAP", 0.2):
            await asyncio.gather(weather._nominatim("a", None), weather._nominatim("b", None))
        self.assertEqual(len(calls), 2)
        self.assertGreaterEqual(abs(calls[1] - calls[0]), 0.18)


class TestBodyCap(IntegrationBase):

    def test_oversized_body_is_refused_with_413(self):
        from fastapi.testclient import TestClient
        from api.main import app
        from api.rate_limit import reset_buckets_for_tests
        reset_buckets_for_tests()
        c = TestClient(app)
        r = c.post("/api/v1/web/group/nope/heartbeat", content=b"x" * (300 * 1024),
                   headers={"Content-Type": "application/json"})
        self.assertEqual(r.status_code, 413, r.text)
        self.assertEqual(r.json()["error"], "tooLarge")
        r = c.post("/api/v1/web/group/nope/heartbeat", json={"session_id": "s"})
        self.assertNotEqual(r.status_code, 413)
