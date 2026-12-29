"""Faults found in the review of 2026-12-29 — each test fails on the code before."""
import os
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytz
from fastapi.testclient import TestClient

import db
import money
from helpers import ADMIN_USER, CHAT_ID, USERS, IntegrationBase
from mock_helpers import get_mock_bot
from models import RollCall
from test_dues_one_message_2026_12_27 import _Hub

BOT_TOKEN = "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"
ADMIN = {"admin_user_id": ADMIN_USER["id"], "admin_name": "Admin"}


class _Web(IntegrationBase):

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": BOT_TOKEN}))
        for call in ("edit_message_text", "edit_message_reply_markup"):
            self.enterContext(patch.object(get_mock_bot(), call, AsyncMock()))   # another test may leave one broken
        from api.identity import issue_identity_token
        from api.main import app
        self.http = TestClient(app)
        self.id_token = issue_identity_token(ADMIN_USER["id"])
        self.group = db.get_or_create_chat(CHAT_ID)["group_web_token"]
        db.set_web_admin(CHAT_ID, ADMIN_USER["id"], "Admin")

    def post(self, path, **body):
        get_mock_bot().send_message.reset_mock()
        r = self.http.post(f"/api/v1/web/group/{self.group}/{path}", json={"id_token": self.id_token, **body})
        self.assertLess(r.status_code, 300, r.text)
        return self.sent_texts()

    async def full_game(self):
        rc = await self.start_rc("Sunday")
        await self.wait_limit(self.msg("/set_limit 1"))
        await self.vote_in(USERS[0])
        return rc


class TestTheGroupHearsWhatHappened(_Web):

    async def test_a_guest_added_on_the_web_to_a_full_game_is_waiting(self):
        rc = await self.full_game()
        said = self.post("proxy-vote", rollcall_num=1, rollcall_id=rc.id, proxy_name="Raju", vote="in")
        self.assertIn("Raju → WAITING (game full) (via 🌐 web)", said)

    async def test_a_changed_note_is_not_a_new_vote(self):
        rc = await self.start_rc("Sunday")
        self.post("proxy-vote", rollcall_num=1, rollcall_id=rc.id, proxy_name="Raju", vote="out")
        said = self.post("proxy-vote", rollcall_num=1, rollcall_id=rc.id, proxy_name="Raju", vote="out", comment="exam")
        self.assertIn("📝 Raju is still OUT — note: exam (via 🌐 web)", said)

    async def test_removed_and_moved_from_the_web(self):
        rc = await self.full_game()
        await self.vote_in(USERS[1])
        said = self.post("rollcalls/move-user", rollcall_num=1, rollcall_id=rc.id, name="User1", user_id=1,
                         new_status="maybe")
        self.assertTrue([t for t in said if t.startswith("🔄 User1 → MAYBE for 'Sunday' by ")], said)
        said = self.post("rollcalls/remove-user", rollcall_num=1, rollcall_id=rc.id, name="User2", user_id=2)
        self.assertTrue([t for t in said if t.startswith("🗑 User2 removed from 'Sunday' by ")], said)
        self.mgr.set_shh_mode(CHAT_ID, True)
        said = self.post("rollcalls/remove-user", rollcall_num=1, rollcall_id=rc.id, name="User1", user_id=1)
        self.assertEqual(said, [])


class TestClosingFromTheWeb(_Web):

    async def _two(self):
        a = await self.start_rc("Alpha")
        await self.start_roll_call(self.msg("/src Beta"))
        b = self.rc(1)
        return a, b, a.panel_msg_id, b.panel_msg_id

    async def _closed_right(self, path, a, b, pa, pb):
        bot = get_mock_bot()
        bot.edit_message_text.reset_mock()
        bot.edit_message_reply_markup.reset_mock()
        said = self.post(path, rollcall_num=1, rollcall_id=a.id)
        self.assertEqual(self.bs._panel_msg_ids.get((CHAT_ID, 1)), pb)
        self.assertNotIn((CHAT_ID, 2), self.bs._panel_msg_ids)
        self.assertFalse([c for c in bot.edit_message_text.call_args_list
                          if pa in c.args and "Beta" in str(c.args[0])], "Beta's list drawn into Alpha's panel")
        self.assertTrue(bot.edit_message_reply_markup.called, "the closed panel kept its buttons")
        self.assertEqual(sum("IDs updated" in t for t in said), 1, said)
        self.assertFalse([t for t in said if "Rollcall number" in t], said)
        return said

    async def test_end(self):
        said = await self._closed_right("end-rollcall", *await self._two())
        self.assertTrue([t for t in said if "ended" in t], said)

    async def test_cancel(self):
        await self._closed_right("cancel-rollcall", *await self._two())


class TestSavedMeansSaved(IntegrationBase):
    """Telegram refusing a message never reads as a failed change."""

    async def test_sif_with_a_refused_notice(self):
        await self.start_rc("Sunday")
        bot, seen = get_mock_bot(), []

        async def refuse(cid, text, *a, **k):
            seen.append(text)
            raise RuntimeError("403")
        with patch.object(bot, "send_message", AsyncMock(side_effect=refuse)):
            await self.set_in_for(self.msg("/sif Raju"))
        self.assertEqual([u.name for u in self.rc(0).inList], ["Raju"])
        self.assertFalse([t for t in seen if "wrong" in t.lower()], seen)

    async def test_an_older_question_is_closed_by_a_newer_one(self):
        await self.start_rc("Sunday")
        for u in USERS[:2]:
            await self.vote_in(u)
        await self.delete_user(self.msg("/delete_user User1"))
        first = self.bs._pending_deletes[(CHAT_ID, ADMIN_USER["id"])]["msg_id"]
        bot = get_mock_bot()
        bot.edit_message_text.reset_mock()
        await self.delete_user(self.msg("/delete_user User2"))
        self.assertTrue([c for c in bot.edit_message_text.call_args_list
                         if "Replaced by a newer question" in str(c) and str(first) in str(c)])


    async def test_a_guest_is_removed_in_any_capitals(self):
        from services import admin
        rc = await self.start_rc("Sunday")
        await self.set_in_for(self.msg("/sif Mohan"))
        done = admin.delete_user_from_rollcall(CHAT_ID, 0, "mohan", 1, "Admin", rollcall_id=rc.id, user_id="mohan")
        self.assertEqual((done["deleted"], rc.inList), ("Mohan", []))


    async def test_a_number_that_is_too_big_is_explained(self):
        from exceptions import incorrectParameter
        from services import ghost, rollcalls, templates
        rc = await self.start_rc("Sunday")
        huge = 10 ** 20
        get_mock_bot().send_message.reset_mock()
        await self.wait_limit(self.msg(f"/set_limit {huge}"))
        self.assertIn("between 1 and 1000", self.sent_texts()[-1])
        self.assertIsNone(rc.inListLimit)
        for refused in (lambda: ghost.set_absent_limit(CHAT_ID, huge, 1, "Admin"),
                        lambda: templates.upsert_template(CHAT_ID, "t", 1, "Admin", title="T", limit=huge),
                        lambda: templates.upsert_template(CHAT_ID, "t", 1, "Admin", title="T", offset_days=huge)):
            self.assertRaises(incorrectParameter, refused)
        with self.assertRaises(incorrectParameter):
            await rollcalls.start_rollcall(CHAT_ID, "Next", 1, "Admin", None, limit=huge)
        self.assertEqual(len(db.get_active_rollcalls(CHAT_ID)), 1)


class TestARefusedPaymentPost(_Hub):

    async def test_the_admin_is_not_told_to_enter_it_again(self):
        from services import dues
        rc = await self._ended_game("Turf", "300", USERS[:3])
        await dues.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        await self.tap("dueshub:owe")
        await self.tap(self.button("pay_pick:0"))
        owed = sum(b["balance"] for b in dues.all_dues(CHAT_ID)["balances"])
        with patch.object(self.pay, "send_md_fallback", AsyncMock(side_effect=RuntimeError("403"))):
            await self.tap(self.button("pay_full:"))
        self.assertLess(sum(b["balance"] for b in dues.all_dues(CHAT_ID)["balances"]), owed)
        self.assertEqual(self.alert(), "✅ Marked paid")


    async def test_an_expense_that_could_not_be_posted_is_not_an_error(self):
        before = db.get_fund_balance(CHAT_ID)
        self.quiet()
        with patch.object(self.h, "send_md_fallback", AsyncMock(side_effect=RuntimeError("timeout"))):
            await self.h.log_expense(self.msg("/log_expense 120 balls", ADMIN_USER))
        self.assertEqual(before - db.get_fund_balance(CHAT_ID), 12000 if money.EXACT else 120)
        self.assertEqual(len(self.sent_texts()), 1)
        self.assertIn("No need to enter it again", self.sent_texts()[0])

    async def test_the_match_card_carries_the_day_of_the_game(self):
        rc = await self.start_rc("Cup")
        await self.vote_in(USERS[0])
        rc.finalizeDate = pytz.timezone("Asia/Kolkata").localize(datetime(2031, 3, 9, 18, 0))
        with patch("utils.card_gen.matchday_card") as card:
            await self.h.matchday_card(self.msg("/card"))
        self.assertIn("9 Mar 2031", card.call_args[0][1])


class TestOneAnswerEverywhere(IntegrationBase):

    async def test_maybe_keeps_its_order_after_a_restart(self):
        rc = await self.start_rc("Sunday")
        await self.vote_in(USERS[0])
        await self.vote_maybe(USERS[1])
        await self.set_maybe_for(self.msg("/smf Raju"))
        await self.vote_maybe(USERS[0])
        want = [u.name for u in rc.maybeList]
        self.assertEqual(want, ["User2", "Raju", "User1"])
        self.assertEqual([u.name for u in RollCall("", db_id=rc.id).maybeList], want)

    async def test_no_shows_under_a_merged_name_count_on_every_screen(self):
        from services import ghost, identity, stats
        uid = USERS[0]["id"]
        for guest in (False, True):
            rc = await self.start_rc("Sunday")
            if guest:
                await self.set_in_for(self.msg("/sif Rajoo"))
            else:
                await self.vote_in(USERS[0])
            await self.end_roll_call(self.msg("/erc played"))
            if guest:
                identity.link_identities(CHAT_ID, "Rajoo", canonical_user_id=uid, **ADMIN)
            lines = ghost.review_session(CHAT_ID, rc.id, {"Rajoo" if guest else uid})
        self.assertIn("ghosted 2 session(s) total", str(lines))
        self.assertEqual(stats.personal_stats(CHAT_ID, uid)["ghost_count"], 2)
        portal = next(r for r in db.get_user_voted_chats(uid) if r["chat_id"] == CHAT_ID)
        self.assertEqual(portal["ghost_count"], 2)
        import csv, io
        row = next(r for r in csv.DictReader(io.StringIO(stats.export_stats_csv(CHAT_ID))) if r["user_id"] == str(uid))
        self.assertEqual(row["ghost_count"], "2")
