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


class TestVoteHistory(IntegrationBase):
    """Every vote change goes in the activity log (admin_actions, 'vote'),
    hidden from the admin audit log, pruned after 90 days (2026-12-02)."""

    async def test_every_change_is_shown_in_order(self):
        from services import activity
        await self.start_rc("Sunday")
        await self.vote_in(USERS[0])
        await self.vote_out(USERS[0])
        await self.vote_in(USERS[0])
        name = USERS[0]["first_name"]
        texts = [i["text"] for i in activity.feed(CHAT_ID) if name in i["text"]]
        self.assertIn(f"✅ {name} is IN for 'Sunday'", texts)
        self.assertIn(f"❌ {name}: IN → OUT for 'Sunday'", texts)
        self.assertIn(f"✅ {name}: OUT → IN for 'Sunday'", texts)
        self.assertEqual(len(texts), 3, texts)

    async def test_repeat_vote_logs_nothing_and_audit_log_stays_admin_only(self):
        await self.start_rc("Sunday")
        await self.vote_in(USERS[0])
        await self.vote_in(USERS[0])
        with db._cursor() as c:
            ph = "%s" if db.db_type == "postgresql" else "?"
            c.execute(f"SELECT COUNT(*) FROM admin_actions WHERE chat_id = {ph} AND action_type = 'vote'", (CHAT_ID,))
            self.assertEqual(c.fetchone()[0], 1)
        self.assertFalse([r for r in db.get_admin_audit_log(CHAT_ID, 100) if r["action_type"] == "vote"])
        self.assertEqual(db.count_admin_audit_log(CHAT_ID),
                         len(db.get_admin_audit_log(CHAT_ID, 1000)))

    async def test_prune_drops_only_old_vote_rows(self):
        await self.start_rc("Sunday")
        await self.vote_in(USERS[0])
        with db._cursor(commit=True) as c:
            c.execute("UPDATE admin_actions SET created_at = '2020-01-01 00:00:00'")
        self.assertEqual(db.prune_vote_log(90), 1)
        self.assertTrue(db.count_admin_audit_log(CHAT_ID) >= 1, "admin rows are kept")

    async def test_member_removed_by_name_is_not_called_a_guest(self):
        # delete_user_by_name falls through to real members (by @username,
        # then a unique first name); the log must name them as members.
        from rollcall_manager import manager
        from services import activity
        await self.start_rc("Sunday")
        await self.vote_in(USERS[0])
        await self.vote_in(USERS[1])
        rc_id = manager.get_rollcall(CHAT_ID, 0).id
        self.assertTrue(db.delete_user_by_name(rc_id, USERS[0]["first_name"]))
        self.assertTrue(db.delete_user_by_name(rc_id, "@" + USERS[1]["username"]))
        texts = [i["text"] for i in activity.feed(CHAT_ID) if "removed" in i["text"]]
        self.assertIn(f"🗑 {USERS[0]['first_name']} was removed from 'Sunday'", texts)
        self.assertIn(f"🗑 {USERS[1]['first_name']} was removed from 'Sunday'", texts)
        self.assertFalse([t for t in texts if "(guest)" in t], texts)
