"""
Security review 2026-11-30 (the 11.1 teams / lineup / usage work):

  * A group with join approval is for its approved members: the web teams
    and weather routes refused nobody who was merely signed in — and with
    email sign-in, anyone can be signed in.
  * Member stats need an ACTIVE member (someone who left keeps their row).
  * /api_usage goes to the group chat: webhook URLs are shown by host only,
    since many carry their secret in the path or query.
"""
import os
import random
from unittest.mock import patch

from fastapi.testclient import TestClient

import db
from helpers import IntegrationBase, USERS, CHAT_ID

BOT_TOKEN = "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"


class _Web(IntegrationBase):

    def setUp(self):
        super().setUp()
        from api.main import app
        from api.rate_limit import reset_buckets_for_tests
        reset_buckets_for_tests()
        self.client = TestClient(app)
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": BOT_TOKEN}))
        db.get_or_create_chat(CHAT_ID)
        db.update_chat_settings(CHAT_ID, teams_enabled=1)
        from services.web import get_group_web_token
        self.token = db.get_or_create_chat(CHAT_ID).get("group_web_token") or get_group_web_token(CHAT_ID)

    def _hdr(self, uid):
        from api.identity import issue_identity_token
        return {"X-Identity-Token": issue_identity_token(uid)}

    async def _game(self):
        await self.start_rc("Sunday Game")
        for u in USERS[:6]:
            await self.vote_in(u)
        rc = self.mgr.get_rollcalls(CHAT_ID)[0]
        from services import teams
        teams.form(rc, 2, "Admin", actor_id=1, rng=random.Random(1))
        return self.mgr.get_rollcalls(CHAT_ID)[0]


class TestTakingPart(_Web):

    def _stranger(self):
        from identity_space import local_user_id
        return local_user_id(990001)          # an email sign-in, not in this group

    async def test_open_group_takes_anyone_with_the_link(self):
        rc = await self._game()
        r = self.client.post(f"/api/v1/web/group/{self.token}/rollcalls/{rc.id}/teams",
                             json={"action": "reshuffle"}, headers=self._hdr(self._stranger()))
        self.assertEqual(r.status_code, 200, r.text)

    async def test_join_approval_refuses_a_stranger_but_not_members(self):
        rc = await self._game()
        db.update_chat_settings(CHAT_ID, join_approval=1)
        url = f"/api/v1/web/group/{self.token}/rollcalls/{rc.id}/teams"
        r = self.client.post(url, json={"action": "reshuffle"}, headers=self._hdr(self._stranger()))
        self.assertEqual(r.status_code, 403, r.text)
        r = self.client.get(f"/api/v1/web/group/{self.token}/rollcalls/{rc.id}/weather",
                            headers=self._hdr(self._stranger()))
        self.assertEqual(r.status_code, 403, r.text)
        # A Telegram person in a Telegram group: Telegram decides who's in.
        r = self.client.post(url, json={"action": "reshuffle"}, headers=self._hdr(USERS[0]["id"]))
        self.assertEqual(r.status_code, 200, r.text)
        # An approved (active) local member is in.
        db.upsert_chat_member(CHAT_ID, self._stranger(), "Approved")
        r = self.client.post(url, json={"action": "reshuffle"}, headers=self._hdr(self._stranger()))
        self.assertEqual(r.status_code, 200, r.text)


class TestMemberStatsNeedsAnActiveMember(_Web):

    async def test_someone_who_left_cannot_read_members_stats(self):
        await self._game()
        viewer = USERS[0]["id"]
        db.upsert_chat_member(CHAT_ID, viewer, USERS[0]["first_name"])
        url = f"/api/v1/web/group/{self.token}/stats/member?user_id={USERS[1]['id']}"
        self.assertNotEqual(self.client.get(url, headers=self._hdr(viewer)).status_code, 403)
        db.mark_member_inactive(CHAT_ID, viewer)
        self.assertEqual(self.client.get(url, headers=self._hdr(viewer)).status_code, 403)


class TestUsageTextHidesWebhookSecrets(IntegrationBase):

    def test_webhook_shown_by_host_only(self):
        from services import api_usage
        rep = {"days": 7, "totals": {"requests": 0, "error_rate": 0, "rate_limited": 0, "avg_ms": 0},
               "keys": [], "top_routes": [],
               "webhooks": [{"url": "https://discord.com/api/webhooks/123/SeCrEtToKeN?x=1",
                             "delivered": 3, "failed": 0, "pending": 0, "active": True}]}
        with patch.object(api_usage, "group_usage", return_value=rep):
            text = api_usage.summary_text(CHAT_ID, 7)
        self.assertIn("discord.com", text)
        self.assertNotIn("SeCrEtToKeN", text)
        self.assertNotIn("/api/webhooks", text)
