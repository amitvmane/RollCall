"""Web and Telegram show the same lists (owner, 2026-12-16).

Both surfaces read the same rollcall objects, so what can drift is the
REDRAW: a web page left open never heard about a vote cast in Telegram, and
a web change redrew the Telegram panel by a number that goes stale when
another rollcall closes in between (#2 → #1).

  * /presence (polled every 20 s by the page) carries lists_rev, a
    fingerprint of every open list; it changes with any vote, guest, removal,
    limit, title or a rollcall opening/closing, from any surface, and not for
    a repeat tap;
  * mirror_panel_to_telegram(rollcall_id=…) finds the panel's number when it
    redraws, and the web reply is built from the rollcall by id.
"""
import os
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import db
from helpers import IntegrationBase, ADMIN_USER, CHAT_ID, USERS
from services import proxy as proxy_svc
from services import web as web_svc

A, B = USERS[:2]
BOT_TOKEN = "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"


class TestListsFingerprint(IntegrationBase):

    def rev(self):
        return web_svc.lists_rev(CHAT_ID)

    async def test_changes_with_every_list_change_from_any_surface(self):
        seen = [self.rev()]

        def changed(what):
            now = self.rev()
            self.assertNotEqual(now, seen[-1], what)
            seen.append(now)

        await self.start_rc("Game")
        changed("a rollcall opened")
        await self.vote_in(A)                                   # Telegram /in
        changed("a vote in Telegram")
        await self.vote_in(A)
        self.assertEqual(self.rev(), seen[-1], "a repeat tap changes nothing")
        await proxy_svc.set_in_for(CHAT_ID, ADMIN_USER["id"], "Admin", "Mohan")
        changed("a guest added")
        out = await web_svc.vote_by_token(web_svc._ensure_web_token(self.rc()), "Mohan", "out")
        self.assertTrue(out["changed"])
        changed("a web guest vote")
        await self.vote_in(B, comment="late 10 min")
        changed("a vote with a note")
        await self.wait_limit(self.msg("/set_limit 1", ADMIN_USER))
        changed("a limit (B to the waitlist)")
        self.assertEqual([u.user_id for u in self.rc().waitList], [B["id"]])
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        changed("the rollcall ended")

    def test_presence_carries_it(self):
        from api.main import app
        from api.rate_limit import reset_buckets_for_tests
        reset_buckets_for_tests()
        token = web_svc.get_group_web_token(CHAT_ID)
        with patch.dict(os.environ, {"TELEGRAM_TOKEN": BOT_TOKEN}):
            d = TestClient(app).get(f"/api/v1/web/group/{token}/presence").json()
        from services import sync as sync_svc
        self.assertEqual(d["rev"], sync_svc.chat_rev(CHAT_ID))   # lists + everything else shown
        self.assertEqual(len(d["rev"]), 16)


class TestPanelRedrawFollowsTheId(IntegrationBase):

    async def test_redraws_the_changed_rollcall_after_an_earlier_one_closed(self):
        from api.telegram_mirror import mirror_panel_to_telegram
        await self.start_rc("First")
        await self.start_rc("Second")
        second = self.rc(1).id
        await self.end_roll_call(self.msg("/erc 1 played", ADMIN_USER))   # Second is now #1
        shown = AsyncMock()
        with patch("handlers.lifecycle.show_panel_for_rollcall", shown):
            await mirror_panel_to_telegram(CHAT_ID, 2, rollcall_id=second)   # number from before
        shown.assert_awaited_once_with(CHAT_ID, 1, force_new=False)

    async def test_web_reply_is_the_rollcall_by_id(self):
        from api.routes.web import _rollcall_now
        await self.start_rc("First")
        await self.start_rc("Second")
        second = self.rc(1).id
        await self.end_roll_call(self.msg("/erc 1 played", ADMIN_USER))
        self.assertEqual(_rollcall_now(CHAT_ID, second, 2).id, second)
        self.assertIsNone(_rollcall_now(CHAT_ID, 999_999, 1), "a closed one is not another's list")
        self.assertEqual(_rollcall_now(CHAT_ID, None, 1).id, second, "old pages: by number")


if __name__ == "__main__":
    unittest.main()
