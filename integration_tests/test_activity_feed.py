"""Recent activity for a group's web page (services/activity.py, 2026-12-02):
read from existing tables, newest first, members only."""
import os
from unittest.mock import patch

from fastapi.testclient import TestClient

import db
from helpers import IntegrationBase, ADMIN_USER, USERS, CHAT_ID

BOT_TOKEN = "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"


class TestActivityFeed(IntegrationBase):

    async def test_feed_shows_open_votes_changes_close(self):
        from services import activity, settings
        await self.start_rc("Sunday")
        await self.vote_in(USERS[0])
        await self.vote_in(USERS[1])
        settings.set_location(CHAT_ID, "Turf 7", ADMIN_USER["id"], "Admin")
        items = activity.feed(CHAT_ID)
        texts = [i["text"] for i in items]
        self.assertTrue(any("'Sunday' opened" in t for t in texts), texts)
        self.assertTrue(any(USERS[0]["first_name"] in t and "IN" in t for t in texts), texts)
        self.assertTrue(any("set the place" in t and "Turf 7" in t for t in texts), texts)
        self.assertEqual([i["at"] for i in items], sorted([i["at"] for i in items], reverse=True))

    async def test_route_is_members_only(self):
        from api.identity import issue_identity_token
        from api.main import app
        from api.rate_limit import reset_buckets_for_tests
        from services.web import get_group_web_token
        reset_buckets_for_tests()
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": BOT_TOKEN}))
        await self.start_rc("Sunday")
        token = db.get_or_create_chat(CHAT_ID).get("group_web_token") or get_group_web_token(CHAT_ID)
        c = TestClient(app)
        url = f"/api/v1/web/group/{token}/activity"
        self.assertEqual(c.get(url).status_code, 401)
        r = c.get(url, headers={"X-Identity-Token": issue_identity_token(USERS[0]["id"])})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["items"])
