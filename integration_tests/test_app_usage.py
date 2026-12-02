"""
App use outside the Telegram chat (2026-11-30): per group, how often the page
is opened in Telegram's Mini App, a browser or the installed app, by how many
people, and what share of votes are cast on the web. App owner only
(config.ADMINS, 2026-12-01): web stats page, /group_health and /health.
"""
import os
from unittest.mock import patch

from fastapi.testclient import TestClient

import db
from helpers import IntegrationBase, ADMIN_USER, USERS, CHAT_ID, get_mock_bot

BOT_TOKEN = "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"


class TestCounting(IntegrationBase):

    def test_a_session_counts_once_and_surfaces_stay_apart(self):
        from services import app_usage as au
        u1, u2 = au.viewer_key(USERS[0]["id"], "1.1.1.1"), au.viewer_key(USERS[1]["id"], "2.2.2.2")
        for _ in range(5):                                # heartbeats every few seconds
            au.record_open(CHAT_ID, "miniapp", u1, "sess-1")
        au.record_open(CHAT_ID, "miniapp", u1, "sess-2")  # opened again later
        au.record_open(CHAT_ID, "browser", u2, "sess-3")
        au.record_open(CHAT_ID, "app", u2, "sess-4")
        au.record_open(CHAT_ID, "bogus", au.viewer_key(None, "9.9.9.9"), "sess-5")   # → browser
        s = au.summary(CHAT_ID)
        by = {b["surface"]: b for b in s["surfaces"]}
        self.assertEqual((by["miniapp"]["opens"], by["miniapp"]["people"]), (2, 1))
        self.assertEqual((by["browser"]["opens"], by["browser"]["people"]), (2, 2))
        self.assertEqual((by["app"]["opens"], by["app"]["people"]), (1, 1))
        self.assertEqual(s["signed_in_people"], 2)
        self.assertEqual(s["guest_visits"], 1)
        # u2 used both the browser and the app: in both rows, once here.
        self.assertEqual(au.unique_line(s), "👤 2 unique people signed in · 1 visit not signed in")
        self.assertIn(au.unique_line(s), au.render_text(s))

    def test_no_address_is_stored(self):
        from services import app_usage as au
        key = au.viewer_key(None, "203.0.113.7")
        self.assertTrue(key.startswith("a"))
        self.assertNotIn("203", key)

    async def test_votes_from_every_surface_and_the_web_share(self):
        from services import app_usage as au
        await self.start_rc("Game")
        for u in USERS[:3]:                       # three Telegram votes
            await self.vote_in(u)
        await self.set_in_for(self.msg("/sif Ravi", ADMIN_USER))   # a fourth, by proxy
        au.record_web_vote(CHAT_ID, "miniapp", au.viewer_key(USERS[0]["id"], None))
        s = au.summary(CHAT_ID)
        self.assertEqual(s["all_votes"], 4)
        self.assertEqual(s["web_votes"], 1)
        self.assertEqual(s["web_vote_share"], 25)

    def test_flush_survives_and_prune_keeps_recent_days(self):
        from services import app_usage as au
        au.record_open(CHAT_ID, "browser", "u1", "s")
        self.assertEqual(au.flush(), 1)
        with db._cursor(commit=True) as c:
            ph = "%s" if db.db_type == "postgresql" else "?"
            c.execute(f"INSERT INTO app_usage_daily (chat_id, day, surface, viewer, opens, votes) "
                      f"VALUES ({ph},{ph},{ph},{ph},{ph},{ph})", (CHAT_ID, "2020-01-01", "browser", "u2", 3, 0))
        self.assertEqual(au.prune(), 1)
        self.assertEqual(au.summary(CHAT_ID)["opens"], 1)

    def test_texts(self):
        from services import app_usage as au
        au.record_open(CHAT_ID, "miniapp", "u5", "s1")
        text = au.render_text(au.summary(CHAT_ID))
        self.assertIn("✈️ Mini App: 1 opens · 1 person", text)
        lines = au.owner_lines()
        self.assertIn("1 group(s)", lines[0])


class TestRoutes(IntegrationBase):

    def setUp(self):
        super().setUp()
        from api.main import app
        from api.rate_limit import reset_buckets_for_tests
        reset_buckets_for_tests()
        self.client = TestClient(app)
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": BOT_TOKEN}))
        db.get_or_create_chat(CHAT_ID)
        from services.web import get_group_web_token
        self.token = db.get_or_create_chat(CHAT_ID).get("group_web_token") or get_group_web_token(CHAT_ID)

    def test_heartbeat_records_the_surface_and_stats_show_it(self):
        from api.identity import issue_identity_token
        hdr = {"X-Identity-Token": issue_identity_token(USERS[0]["id"])}
        for _ in range(3):
            r = self.client.post(f"/api/v1/web/group/{self.token}/heartbeat",
                                 json={"session_id": "abc", "surface": "app"}, headers=hdr)
            self.assertEqual(r.status_code, 204, r.text)
        # An old page that doesn't send a surface still works (counted as browser).
        r = self.client.post(f"/api/v1/web/group/{self.token}/heartbeat", json={"session_id": "def"})
        self.assertEqual(r.status_code, 204, r.text)

        owner = {"X-Identity-Token": issue_identity_token(ADMIN_USER["id"])}
        r = self.client.get(f"/api/v1/web/group/{self.token}/stats", headers=owner)
        self.assertEqual(r.status_code, 200, r.text)
        u = r.json()["app_usage"]
        by = {b["surface"]: b for b in u["surfaces"]}
        self.assertEqual(by["app"]["opens"], 1)
        self.assertEqual(by["app"]["signed_in"], 1)
        self.assertEqual(by["browser"]["opens"], 1)

    async def test_group_health_includes_usage(self):
        from handlers.insights import group_health_cmd
        get_mock_bot().send_message.reset_mock()
        await group_health_cmd(self.msg("/group_health", ADMIN_USER))
        self.assertTrue(any("📱 App use outside Telegram chat" in t for t in self.sent_texts()), self.sent_texts())

    # ── App owner only (2026-12-01): not group admins, not members ──────────

    def test_stats_page_hides_usage_from_everyone_but_the_owner(self):
        from api.identity import issue_identity_token
        url = f"/api/v1/web/group/{self.token}/stats"
        anon = self.client.get(url).json()
        self.assertIsNone(anon.get("app_usage"))
        member = self.client.get(url, headers={"X-Identity-Token": issue_identity_token(USERS[0]["id"])}).json()
        self.assertIsNone(member.get("app_usage"))
        owner = self.client.get(url, headers={"X-Identity-Token": issue_identity_token(ADMIN_USER["id"])}).json()
        self.assertIsNotNone(owner.get("app_usage"))

    async def test_group_health_from_a_group_admin_has_no_usage(self):
        from handlers.insights import group_health_cmd
        get_mock_bot().get_chat_member.return_value.status = "administrator"
        get_mock_bot().send_message.reset_mock()
        await group_health_cmd(self.msg("/group_health", USERS[0]))
        texts = self.sent_texts()
        self.assertTrue(any("Group health" in t for t in texts), texts)
        self.assertFalse(any("App use outside" in t for t in texts), texts)


class TestReviewFixes(TestRoutes):
    """Review of the day's changes (2026-11-30)."""

    def test_heartbeat_verifies_the_token_once_per_session_not_every_30s(self):
        from api.identity import issue_identity_token
        hdr = {"X-Identity-Token": issue_identity_token(USERS[0]["id"])}
        with patch("api.routes.web.verify_identity_token", wraps=__import__("api.identity", fromlist=["x"]).verify_identity_token) as v:
            for _ in range(5):
                self.client.post(f"/api/v1/web/group/{self.token}/heartbeat",
                                 json={"session_id": "s1", "surface": "miniapp"}, headers=hdr)
        self.assertEqual(v.call_count, 1)

    async def test_a_repeat_web_vote_that_changes_nothing_is_not_counted(self):
        await self.start_rc("Game")
        rc_token = self.rc().web_token
        for _ in range(2):   # a guest double-tap: the second is a no-op
            r = self.client.post(f"/api/v1/web/{rc_token}/vote",
                                 json={"name": "Zed", "vote": "in", "surface": "browser"})
            self.assertEqual(r.status_code, 200, r.text)
        from services import app_usage
        s = app_usage.summary(CHAT_ID)
        self.assertEqual((s["web_votes"], s["all_votes"]), (1, 1))


class TestMapsLinkDepth(IntegrationBase):

    def test_nested_consent_links_stop(self):
        from urllib.parse import quote
        from services.weather import _from_maps_url
        url = "https://www.google.com/maps/@12.97,77.59,17z"
        for _ in range(400):    # deeper than Python's recursion limit allows unbounded
            url = "https://consent.google.com/m?continue=" + quote(url, safe="")
        self.assertEqual(_from_maps_url(url), (None, None))


class TestOwnerAllGroups(TestRoutes):
    """Owner-only web page of every group's usage (2026-12-02)."""

    def test_owner_sees_every_group_others_get_403(self):
        from api.identity import issue_identity_token
        from services import app_usage as au
        au.record_open(CHAT_ID, "miniapp", "u1", "s1")
        au.record_open(-100777, "browser", "u2", "s2")
        au.flush()
        url = "/api/v1/web/owner/app-usage"
        self.assertEqual(self.client.get(url).status_code, 401)
        member = {"X-Identity-Token": issue_identity_token(USERS[0]["id"])}
        self.assertEqual(self.client.get(url, headers=member).status_code, 403)
        owner = {"X-Identity-Token": issue_identity_token(ADMIN_USER["id"])}
        r = self.client.get(url, headers=owner)
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(d["groups_using"], 2)
        self.assertEqual({g["chat_id"] for g in d["groups"]}, {CHAT_ID, -100777})
        self.assertTrue(all(g["name"] for g in d["groups"]))
        self.assertEqual(d["total"]["opens"], 2)
