"""
Ending a game that may not have happened asks first (2026-12-21).

/erc used to end with stats at once: a game called off for rain counted as
played (attendance, streaks, a no-show review) unless the admin remembered
/xrc. Now a person ending a rollcall BEFORE its set time, or one with no time
at all, is asked "Did the game happen?":

  ✅ Played — end it      → btn_endconfirm  (the normal end, /erc's tail)
  🚫 Cancelled            → btn_cancelyes   → reason (one tap or typed) → /xrc
  ↩️ Keep it open         → btn_endkeep     (the /erc question) / btn_endcancel (panel)

Once the set time has passed, or with "/erc played", it ends straight away.
One rule (services.rollcalls.end_question) for /erc, the panel's End and the
web page.
"""
from datetime import datetime, timedelta

import pytz

from helpers import IntegrationBase, ADMIN_USER, CHAT_ID, USERS
from mock_helpers import get_mock_bot
import db


def _edited_markup():
    """reply_markup of the newest bot.edit_message_text call."""
    return get_mock_bot().edit_message_text.call_args[1]["reply_markup"]


def _data(markup):
    return [getattr(b, "callback_data", "") for b in markup.keyboard]


class TestEndQuestionRule(IntegrationBase):

    async def test_no_time_asks(self):
        from services.rollcalls import end_question
        rc = await self.start_rc("Futsal")
        q = end_question(rc)
        self.assertIsNotNone(q)
        self.assertIsNone(q["label"])

    async def test_future_time_asks_with_when(self):
        from services.rollcalls import end_question
        rc = await self.start_rc("Futsal")
        rc.finalizeDate = datetime.now(pytz.utc) + timedelta(hours=3, minutes=5)
        q = end_question(rc)
        self.assertIsNotNone(q)
        self.assertTrue(q["label"])
        self.assertEqual(q["away"], "3h 5m")

    async def test_past_time_does_not_ask(self):
        from services.rollcalls import end_question
        rc = await self.start_rc("Futsal")
        rc.finalizeDate = datetime.now(pytz.utc) - timedelta(minutes=1)
        self.assertIsNone(end_question(rc))

    async def test_naive_time_is_read_in_the_rollcall_timezone(self):
        # Stored naive datetimes are local wall time in rc.timezone.
        from services.rollcalls import end_question
        rc = await self.start_rc("Futsal")
        rc.timezone = "Asia/Kolkata"
        ist = pytz.timezone("Asia/Kolkata")
        local_now = datetime.now(ist).replace(tzinfo=None)
        rc.finalizeDate = local_now - timedelta(minutes=10)      # 10 min ago, IST
        self.assertIsNone(end_question(rc))
        rc.finalizeDate = local_now + timedelta(minutes=50)      # 50 min ahead, IST
        self.assertEqual(end_question(rc)["away"], "50 min")


class TestEndCommandAsks(IntegrationBase):

    async def test_erc_without_time_asks_and_leaves_it_open(self):
        await self.start_rc("Futsal")
        await self.vote_in(USERS[0])
        get_mock_bot().send_message.reset_mock()

        await self.end_roll_call(self.msg("/erc", ADMIN_USER))

        self.assertEqual(len(self.mgr.get_rollcalls(CHAT_ID)), 1, "asking must not end it")
        self.assertTrue(any("Did the game happen?" in t for t in self.sent_texts()))
        data = _data(self.last_sent_markup())
        self.assertTrue(any(d.startswith("btn_endconfirm_1_") for d in data))
        self.assertTrue(any(d.startswith("btn_cancelyes_1_") for d in data))
        self.assertTrue(any(d.startswith("btn_endkeep_1_") for d in data))

    async def test_erc_with_future_time_names_it(self):
        rc = await self.start_rc("Futsal")
        rc.finalizeDate = datetime.now(pytz.utc) + timedelta(hours=2)
        get_mock_bot().send_message.reset_mock()
        await self.end_roll_call(self.msg("/erc", ADMIN_USER))
        text = next(t for t in self.sent_texts() if "Did the game happen?" in t)
        self.assertIn("is set for", text)
        self.assertIn("from now", text)
        self.assertEqual(len(self.mgr.get_rollcalls(CHAT_ID)), 1)

    async def test_erc_after_the_time_ends_at_once(self):
        rc = await self.start_rc("Futsal")
        rc.finalizeDate = datetime.now(pytz.utc) - timedelta(minutes=5)
        await self.end_roll_call(self.msg("/erc", ADMIN_USER))
        self.assertEqual(len(self.mgr.get_rollcalls(CHAT_ID)), 0)
        self.assertFalse(any("Did the game happen?" in t for t in self.sent_texts()))

    async def test_erc_played_skips_the_question(self):
        await self.start_rc("Futsal")
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        self.assertEqual(len(self.mgr.get_rollcalls(CHAT_ID)), 0)

    async def test_erc_played_with_number(self):
        await self.start_rc("One")
        await self.start_rc("Two")
        await self.end_roll_call(self.msg("/erc played ::2", ADMIN_USER))
        titles = [r.title for r in self.mgr.get_rollcalls(CHAT_ID)]
        self.assertEqual(titles, ["One"])


class TestQuestionAnswers(IntegrationBase):

    async def _ask(self, title="Futsal"):
        rc = await self.start_rc(title)
        await self.vote_in(USERS[0])
        await self.end_roll_call(self.msg("/erc", ADMIN_USER))
        data = _data(self.last_sent_markup())
        return rc, {d.split("_")[1]: d for d in data}

    async def test_played_ends_with_stats_and_the_review(self):
        await self.toggle_ghost_tracking(self.msg("/toggle_ghost_tracking on", ADMIN_USER))
        rc, btn = await self._ask()
        rc_id = rc.id
        get_mock_bot().send_message.reset_mock()

        await self.callback_handler(self.call(btn["endconfirm"], ADMIN_USER))

        self.assertEqual(len(self.mgr.get_rollcalls(CHAT_ID)), 0)
        row = db.get_rollcall(rc_id)
        self.assertFalse(row.get("is_cancelled"))
        # The same tail as /erc: the late / no-show review prompt.
        self.assertTrue(any("Anyone late or a no-show" in t for t in self.sent_texts()),
                        self.sent_texts())

    async def test_cancelled_with_a_one_tap_reason(self):
        rc, btn = await self._ask()
        rc_id = rc.id
        await self.callback_handler(self.call(btn["cancelyes"], ADMIN_USER))
        self.assertEqual(len(self.mgr.get_rollcalls(CHAT_ID)), 1, "not cancelled before the reason step")
        data = _data(_edited_markup())
        rain = next(d for d in data if d.startswith("btn_cancelwhyrain_"))

        await self.callback_handler(self.call(rain, ADMIN_USER))

        self.assertEqual(len(self.mgr.get_rollcalls(CHAT_ID)), 0)
        row = db.get_rollcall(rc_id)
        self.assertTrue(row.get("is_cancelled"))
        self.assertTrue(any("Rain" in t and "cancelled" in t for t in self.edited_texts()),
                        self.edited_texts())

    async def test_reason_buttons_are_only_for_the_admin_who_chose_cancelled(self):
        rc, btn = await self._ask()
        await self.callback_handler(self.call(btn["cancelyes"], ADMIN_USER))
        data = _data(_edited_markup())
        rain = next(d for d in data if d.startswith("btn_cancelwhyrain_"))
        other_admin = USERS[1]
        await self.callback_handler(self.call(rain, other_admin))
        self.assertEqual(len(self.mgr.get_rollcalls(CHAT_ID)), 1,
                         "another person's tap must not cancel it")

    async def test_keep_it_open(self):
        rc, btn = await self._ask()
        await self.callback_handler(self.call(btn["endkeep"], ADMIN_USER))
        self.assertEqual(len(self.mgr.get_rollcalls(CHAT_ID)), 1)
        self.assertTrue(any("still open" in t for t in self.edited_texts()))

    async def test_keep_is_admin_only_in_admin_mode(self):
        rc, btn = await self._ask()
        self.mgr.set_admin_rights(CHAT_ID, True)
        get_mock_bot().get_chat_member.return_value.status = "member"
        import bot_state
        bot_state.reset_admin_cache_for_tests()
        get_mock_bot().edit_message_text.reset_mock()
        await self.callback_handler(self.call(btn["endkeep"], USERS[2]))
        self.assertFalse(any("still open" in t for t in self.edited_texts()))

    async def test_question_after_the_game_already_ended(self):
        rc, btn = await self._ask()
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        await self.callback_handler(self.call(btn["endconfirm"], ADMIN_USER))
        # Nothing else to end; no crash, nothing re-opened.
        self.assertEqual(len(self.mgr.get_rollcalls(CHAT_ID)), 0)


class TestPanelEndAsks(IntegrationBase):

    async def test_panel_end_without_time_asks(self):
        rc = await self.start_rc("Futsal")
        await self.callback_handler(self.call(f"btn_end_1_{rc.id}", ADMIN_USER))
        text = self.edited_texts()[-1]
        self.assertIn("Did the game happen?", text)
        data = _data(get_mock_bot().edit_message_text.call_args[1]["reply_markup"])
        # On the panel, "keep" goes back to the panel (endcancel).
        self.assertTrue(any(d.startswith("btn_endcancel_1_") for d in data))
        self.assertTrue(any(d.startswith("btn_cancelyes_1_") for d in data))

    async def test_panel_end_after_the_time_confirms_as_before(self):
        rc = await self.start_rc("Futsal")
        rc.finalizeDate = datetime.now(pytz.utc) - timedelta(minutes=1)
        await self.callback_handler(self.call(f"btn_end_1_{rc.id}", ADMIN_USER))
        self.assertIn("Are you sure", self.edited_texts()[-1])

    async def test_panel_end_uses_the_shared_tail(self):
        # The panel's End used to post its own old "Did anyone ghost?" prompt
        # and skipped milestones / the settle reminder. It now runs /erc's tail.
        await self.toggle_ghost_tracking(self.msg("/toggle_ghost_tracking on", ADMIN_USER))
        rc = await self.start_rc("Futsal")
        await self.vote_in(USERS[0])
        rc.finalizeDate = datetime.now(pytz.utc) - timedelta(minutes=1)
        get_mock_bot().send_message.reset_mock()
        await self.callback_handler(self.call(f"btn_endconfirm_1_{rc.id}", ADMIN_USER))
        texts = self.sent_texts()
        self.assertTrue(any("Anyone late or a no-show" in t for t in texts), texts)
        self.assertFalse(any("Did anyone ghost" in t for t in texts), texts)


class TestReviewFixes(IntegrationBase):
    """Found in the pre-deploy review of c5943d0."""

    async def test_number_before_played_ends_that_rollcall(self):
        # ::N was read only from the last word: "/erc ::2 played" ended #1.
        await self.start_rc("One")
        await self.start_rc("Two")
        await self.end_roll_call(self.msg("/erc ::2 played", ADMIN_USER))
        self.assertEqual([r.title for r in self.mgr.get_rollcalls(CHAT_ID)], ["One"])

    async def test_reason_tap_on_another_question_does_not_cancel_the_wrong_one(self):
        one = await self.start_rc("One")
        two = await self.start_rc("Two")
        await self.end_roll_call(self.msg("/erc ::1", ADMIN_USER))
        btn1 = {d.split("_")[1]: d for d in _data(self.last_sent_markup())}
        await self.end_roll_call(self.msg("/erc ::2", ADMIN_USER))
        btn2 = {d.split("_")[1]: d for d in _data(self.last_sent_markup())}
        await self.callback_handler(self.call(btn1["cancelyes"], ADMIN_USER, message_id=601))
        reasons1 = [d for d in _data(_edited_markup()) if d.startswith("btn_cancelwhyrain_")]
        await self.callback_handler(self.call(btn2["cancelyes"], ADMIN_USER, message_id=602))
        # Rain on #1's message, while the admin's pending cancel is #2's.
        await self.callback_handler(self.call(reasons1[0], ADMIN_USER, message_id=601))
        self.assertEqual(sorted(r.title for r in self.mgr.get_rollcalls(CHAT_ID)), ["One", "Two"],
                         "nothing may be cancelled by a tap on the other prompt")
        self.assertFalse(db.get_rollcall(two.id).get("is_cancelled"))
