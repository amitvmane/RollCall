"""
Web "Add someone" (2026-11-30): the /sif box moved from the admin menu onto
the rollcall card, with names added before suggested so a guest is reused
instead of re-typed (and mistyped into a second person).

  * guest_names: every guest name the group has used, most recent first —
    discarded names left out, an alias merged into another guest counted
    under that guest, an alias merged into a Telegram member left out.
  * GET …/guest-names is admin-only, like the proxy vote it feeds.
"""
import os
from unittest.mock import patch

from fastapi.testclient import TestClient

import db
from helpers import IntegrationBase, ADMIN_USER, USERS, CHAT_ID, get_mock_bot

BOT_TOKEN = "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"


class TestGuestNames(IntegrationBase):

    async def _sif(self, name):
        await self.set_in_for(self.msg(f"/sif {name}", ADMIN_USER))

    async def test_names_folded_like_the_merge_panel(self):
        await self.start_rc("Week 1")
        for n in ("Ravi", "Ravee", "Sunil", "Xx", "Kiran"):
            await self._sif(n)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        await self.start_rc("Week 2")
        await self._sif("Ravi")

        from services import identity
        common = dict(admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        identity.link_identities(CHAT_ID, "Ravee", canonical_proxy_name="Ravi", **common)
        db.upsert_chat_member(CHAT_ID, USERS[0]["id"], USERS[0]["first_name"], USERS[0].get("username"))
        identity.link_identities(CHAT_ID, "Kiran", canonical_user_id=USERS[0]["id"], **common)
        identity.discard_identity(CHAT_ID, "Xx", **common)

        names = {g["name"]: g for g in identity.guest_names(CHAT_ID)}
        self.assertEqual(set(names), {"Ravi", "Sunil"})
        self.assertEqual(names["Ravi"]["count"], 3, "Ravee's game counts as Ravi's")
        self.assertEqual(identity.guest_names(CHAT_ID)[0]["name"], "Ravi",
                         "the most recently seen name comes first")


class TestGuestNamesRoute(IntegrationBase):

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

    def _get(self, uid):
        from api.identity import issue_identity_token
        return self.client.get(f"/api/v1/web/group/{self.token}/guest-names",
                               headers={"X-Identity-Token": issue_identity_token(uid)})

    async def test_admin_gets_the_names_a_member_does_not(self):
        await self.start_rc("Game")
        await self.set_in_for(self.msg("/sif Ravi", ADMIN_USER))
        r = self._get(ADMIN_USER["id"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([g["name"] for g in r.json()["guests"]], ["Ravi"])

        get_mock_bot().get_chat_member.return_value.status = "member"
        from api import web_admin
        if hasattr(web_admin, "_live_admin_cache"):
            web_admin._live_admin_cache.clear()
        r = self._get(USERS[3]["id"])
        self.assertEqual(r.status_code, 403, r.text)

    def test_no_sign_in_is_refused(self):
        r = self.client.get(f"/api/v1/web/group/{self.token}/guest-names")
        self.assertIn(r.status_code, (401, 403), r.text)
