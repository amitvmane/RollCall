"""Whole-code review of 2026-12-25: every defect found gets a test here that
fails on the code before it."""
import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import db
from helpers import ADMIN_USER, CHAT_ID, USERS, IntegrationBase, _make_sent_msg
from mock_helpers import get_mock_bot


def _names(users):
    return [u.name for u in users]


class _Stop(Exception):
    pass


class TestReminderLoopNumbers(IntegrationBase):
    """check() worked out every rollcall's number once per pass."""

    async def _one_pass(self):
        import check_reminders
        with patch.object(check_reminders.asyncio, "sleep", AsyncMock(side_effect=_Stop())):
            with self.assertRaises(_Stop):
                await check_reminders.check(self.mgr.get_rollcalls(CHAT_ID), "Asia/Kolkata", CHAT_ID)

    async def test_reminder_names_the_number_left_after_an_earlier_auto_close(self):
        await self.start_roll_call(self.msg("/src First", ADMIN_USER))
        await self.start_roll_call(self.msg("/src Second", ADMIN_USER))
        now = datetime.now(timezone.utc)
        first, second = self.rc(0), self.rc(1)
        first.finalizeDate = now - timedelta(minutes=5)
        second.finalizeDate = now + timedelta(minutes=50)
        second.reminder = 1
        first.save(), second.save()
        get_mock_bot().send_message.reset_mock()
        await self._one_pass()
        reminder = next(t for t in self.sent_texts() if "Gentle reminder" in t)
        self.assertIn("Second", reminder)
        self.assertIn("(ID: 1)", reminder)
        self.assertEqual(self.rc(0).id, second.id)

    async def test_non_voters_of_the_right_game_are_pinged_after_a_renumber(self):
        db.get_or_create_chat(CHAT_ID)
        db.update_chat_settings(CHAT_ID, auto_buzz_hours=2)
        a, b = USERS[0], USERS[1]
        for u in (a, b):
            db.upsert_chat_member(CHAT_ID, u["id"], u["first_name"], u["username"])
        await self.start_roll_call(self.msg("/src First", ADMIN_USER))
        await self.start_roll_call(self.msg("/src Second", ADMIN_USER))
        now = datetime.now(timezone.utc)
        self.rc(0).finalizeDate = now - timedelta(minutes=5)
        self.rc(1).finalizeDate = now + timedelta(minutes=50)
        self.rc(0).save(), self.rc(1).save()
        await self.vote_in(a, rc_suffix="::2")
        get_mock_bot().send_message.reset_mock()
        await self._one_pass()
        ping = [t for t in self.sent_texts() if "have you voted" in t]
        self.assertEqual(len(ping), 1, self.sent_texts())
        self.assertIn("@" + b["username"], ping[0])
        self.assertNotIn("@" + a["username"], ping[0])

    async def test_group_name_sweep_does_not_hold_the_schedule(self):
        import check_reminders
        started = []

        async def _slow():
            started.append(1)
            await asyncio.Event().wait()

        with patch.object(check_reminders, "_refresh_all_group_names", _slow), \
             patch.object(check_reminders, "_last_group_name_refresh", None), \
             patch.object(check_reminders, "get_all_scheduled_templates", side_effect=_Stop()) as due, \
             patch("periodic_jobs.run_periodic_jobs", AsyncMock()):
            real_sleep = asyncio.sleep
            with patch.object(check_reminders.asyncio, "sleep", lambda _s: real_sleep(0.01)):
                task = asyncio.ensure_future(check_reminders.check_template_schedules())
                for _ in range(50):
                    await real_sleep(0.01)
                    if due.called:
                        break
            task.cancel()
        self.assertTrue(started)
        self.assertTrue(due.called, "due templates waited for the group-name sweep")


class TestNamesakesAfterRestart(IntegrationBase):
    async def test_two_members_with_one_name_read_the_same_after_a_reload(self):
        a = {**USERS[0], "first_name": "Amit"}
        b = {**USERS[1], "first_name": "Amit"}
        c = {**USERS[2], "first_name": "Amit", "username": None}
        await self.start_rc()
        for u in (a, b, c):
            await self.vote_in(u)
        before = _names(self.rc(0).inList)
        self.assertEqual(before, ["Amit (user1)", "Amit (user2)"])      # c has no username: not added
        self.mgr.reload_chat(CHAT_ID)
        self.assertEqual(_names(self.rc(0).inList), before)

    async def test_a_guest_and_a_member_read_the_same_after_a_reload(self):
        u = {**USERS[0], "first_name": "Amit"}
        await self.start_rc()
        await self.set_in_for(self.msg("/sif Amit", ADMIN_USER))
        await self.vote_in(u)
        before = _names(self.rc(0).inList)
        self.assertEqual(before, ["Amit", "Amit (user1)"])
        self.mgr.reload_chat(CHAT_ID)
        self.assertEqual(_names(self.rc(0).inList), before)


class TestFailedWrites(IntegrationBase):
    async def test_a_vote_that_could_not_be_saved_is_not_on_the_list(self):
        await self.start_rc()
        await self.vote_in(USERS[0])
        with patch("db.add_or_update_user", side_effect=sqlite3.OperationalError("disk full")):
            await self.vote_out(USERS[0])
            await self.vote_in(USERS[1])
        rc = self.rc(0)
        self.assertEqual([u.user_id for u in rc.inList], [USERS[0]["id"]])
        self.assertEqual(rc.outList, [])

    async def test_lists_are_put_back_when_they_cannot_even_be_reread(self):
        await self.start_rc()
        await self.vote_in(USERS[0], "note")
        boom = sqlite3.OperationalError("database is locked")
        with patch("db.add_or_update_user", side_effect=boom), patch("db.get_all_users", side_effect=boom):
            await self.vote_out(USERS[0])
            await self.vote_in(USERS[0], "other note")
        rc = self.rc(0)
        self.assertEqual([(u.user_id, u.comment) for u in rc.inList], [(USERS[0]["id"], "note")])

    async def test_a_limit_that_could_not_be_saved_moves_nobody(self):
        from services.settings import set_wait_limit
        await self.start_rc()
        for u in USERS[:3]:
            await self.vote_in(u)
        with patch("db.add_or_update_user", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                set_wait_limit(CHAT_ID, 2, 1, "A")
        rc = self.rc(0)
        self.assertEqual(len(rc.inList) + len(rc.waitList), 3)
        self.mgr.reload_chat(CHAT_ID)
        again = self.rc(0)
        self.assertEqual((len(rc.inList), len(rc.waitList), rc.inListLimit),
                         (len(again.inList), len(again.waitList), again.inListLimit))

    async def test_one_failed_read_is_not_remembered_as_no_rollcalls(self):
        await self.start_rc()
        self.mgr.clear_cache()

        class _Conn:
            def cursor(self):
                raise sqlite3.OperationalError("disk I/O error")

        real = db.get_connection
        calls = []

        def flaky():
            calls.append(1)
            return _Conn() if len(calls) == 2 else real()   # 1 = settings, 2 = open rollcalls

        with patch("db.get_connection", side_effect=flaky):
            with self.assertRaises(sqlite3.OperationalError):
                self.mgr.get_rollcalls(CHAT_ID)
        self.assertEqual(len(self.mgr.get_rollcalls(CHAT_ID)), 1)


class TestReconfirmation(IntegrationBase):
    async def _ghosted(self, u):
        await self.toggle_ghost_tracking(self.msg("/toggle_ghost_tracking on", ADMIN_USER))
        await self.set_absent_limit(self.msg("/absent 1", ADMIN_USER))
        db.increment_ghost_count(CHAT_ID, u["id"], u["first_name"])

    async def test_an_unanswered_question_about_one_game_does_not_block_another(self):
        u = USERS[0]
        await self._ghosted(u)
        await self.start_roll_call(self.msg("/src First", ADMIN_USER))
        await self.start_roll_call(self.msg("/src Second", ADMIN_USER))
        await self.vote_in(u)
        await self.vote_in(u, "late", rc_suffix="::2")
        self.assertIn("Second", self.sent_texts()[-1])
        second = self.rc(1).id
        await self.ghost_callback_handler(self.call(f"reconf_in_1_{u['id']}_{second}", u))
        self.assertEqual([x.comment for x in self.rc(1).inList], ["late"])
        self.assertEqual(self.rc(0).inList, [])

    async def test_a_question_that_was_never_posted_does_not_block(self):
        u = USERS[0]
        await self._ghosted(u)
        await self.start_rc()
        bot = get_mock_bot()
        bot.send_message.side_effect = RuntimeError("network")
        await self.vote_in(u)
        bot.send_message.side_effect = lambda *a, **k: _make_sent_msg()
        await self.vote_in(u)
        self.assertIn("committing", self.sent_texts()[-1])

    async def test_the_panel_tap_that_asks_is_answered(self):
        u = USERS[0]
        await self._ghosted(u)
        rc = await self.start_rc()
        await self.callback_handler(self.call(f"btn_in_1_{rc.id}", u))
        get_mock_bot().answer_callback_query.assert_called()

    async def test_committing_to_a_full_game_says_waiting(self):
        u = USERS[0]
        await self._ghosted(u)
        rc = await self.start_rc()
        await self.wait_limit(self.msg("/sl 1", ADMIN_USER))
        await self.vote_in(USERS[1])
        await self.vote_in(u)
        await self.ghost_callback_handler(self.call(f"reconf_in_0_{u['id']}_{rc.id}", u))
        self.assertIn("WAITING", self.edited_texts()[-1].split("\n")[0])


class TestPanelPosting(IntegrationBase):
    async def test_panel_is_filed_under_the_number_it_has_when_it_lands(self):
        from services.rollcalls import end_rollcall
        await self.start_roll_call(self.msg("/src First", ADMIN_USER))
        await self.start_roll_call(self.msg("/src Second", ADMIN_USER))
        second = self.rc(1)
        sent = _make_sent_msg()

        async def _send(*a, **k):
            if self.rc(1) is not None:       # First closes while the panel is going out
                await end_rollcall(CHAT_ID, 0, 1, "A")
            return sent

        get_mock_bot().send_message.side_effect = _send
        self.bs._panel_msg_ids.clear()
        await self.show_panel(self.msg("/panel ::2", ADMIN_USER))
        self.assertEqual(self.rc(0).id, second.id)
        self.assertEqual(self.bs._panel_msg_ids, {(CHAT_ID, 1): sent.message_id})

    async def test_long_notes_never_push_the_panel_past_one_message(self):
        from handlers.lifecycle import _build_panel_text
        from services.voting import vote_in
        rc = await self.start_rc()
        for i in range(60):
            await vote_in(CHAT_ID, 1000 + i, f"Player{i}", None, "😀" * 100)
        text = _build_panel_text(rc, 1)
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096)
        for i in range(60):
            self.assertIn(f"Player{i}", text)

    async def test_short_panels_are_unchanged(self):
        from handlers.lifecycle import _build_panel_text
        rc = await self.start_rc()
        await self.vote_in(USERS[0], "running late")
        self.assertIn("1. User1 (running late)", _build_panel_text(rc, 1))

    async def test_an_end_summary_too_long_for_one_message_is_still_posted(self):
        from services.voting import vote_in
        rc = await self.start_rc()
        for i in range(60):
            await vote_in(CHAT_ID, 1000 + i, f"Player{i}", None, "x" * 100)
        bot = get_mock_bot()
        bot.edit_message_text.reset_mock()
        bot.send_message.reset_mock()
        await self.callback_handler(self.call(f"btn_endconfirm_1_{rc.id}", ADMIN_USER))
        shown = self.edited_texts() + self.sent_texts()
        self.assertTrue(all(len(t) <= 4096 for t in shown))
        self.assertIn("Player59", "\n".join(shown))


class TestGuestSharingAMembersName(IntegrationBase):
    async def test_guest_marked_out_was_not_in_because_a_namesake_is(self):
        from services.proxy import set_out_for
        await self.start_rc()
        await set_out_for(CHAT_ID, 1, "A", "Amit")
        await self.vote_in({**USERS[0], "first_name": "Amit"})
        res = await set_out_for(CHAT_ID, 1, "A", "Amit", "a note")
        self.assertFalse(res["was_in"])

    async def test_a_vote_for_a_member_is_logged_under_its_rollcall(self):
        rc = await self.start_rc()
        db.upsert_chat_member(CHAT_ID, USERS[0]["id"], USERS[0]["first_name"], USERS[0]["username"])
        await self.set_in_for(self.msg("/sif @user1", ADMIN_USER))
        with db._cursor() as cur:
            cur.execute("SELECT rollcall_id FROM admin_actions WHERE action_type = 'sif'")
            self.assertEqual([r[0] for r in cur.fetchall()], [rc.id])


class TestRecentGamesOncePerGame(IntegrationBase):
    async def test_two_merged_guest_names_on_one_game_is_one_row(self):
        from services import identity
        u = USERS[0]
        db.upsert_chat_member(CHAT_ID, u["id"], u["first_name"], u["username"])
        await self.start_rc("G1")
        await self.vote_out(u)
        await self.set_in_for(self.msg("/sif Ravi", ADMIN_USER))
        await self.set_in_for(self.msg("/sif Ravi K", ADMIN_USER))
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        for alias in ("Ravi", "Ravi K"):
            identity.link_identities(CHAT_ID, alias, canonical_user_id=u["id"], admin_user_id=1, admin_name="A")
        hist = db.get_user_session_history(CHAT_ID, u["id"], limit=10)
        self.assertEqual([h["status"] for h in hist], ["in"])
        self.assertEqual(db.get_person_game_breakdown(CHAT_ID, [u["id"]], ["Ravi", "Ravi K"])["attended"], 1)


class TestWritesPerVote(IntegrationBase):
    """Each commit is a disk flush, and used to reset every group's cached state."""

    async def test_a_commit_that_changed_nothing_is_not_a_write(self):
        db.get_or_create_chat(CHAT_ID)
        db.update_chat_group_name(CHAT_ID, "Group")
        db.upsert_chat_member(CHAT_ID, 1, "Amit", "amit")
        seq = db.write_seq()
        db.update_chat_group_name(CHAT_ID, "Group")
        db.upsert_chat_member(CHAT_ID, 1, "Amit", "amit")
        self.assertEqual(db.write_seq(), seq)
        db.upsert_chat_member(CHAT_ID, 1, "Amit K", "amit")
        db.update_chat_group_name(CHAT_ID, "Group 2")
        self.assertEqual(db.write_seq(), seq + 2)

    async def test_a_member_who_left_and_writes_again_is_active_at_once(self):
        db.upsert_chat_member(CHAT_ID, 1, "Amit", "amit")
        db.mark_member_inactive(CHAT_ID, 1)
        db.upsert_chat_member(CHAT_ID, 1, "Amit", "amit")
        self.assertTrue(db.is_active_chat_member(CHAT_ID, 1))

    async def test_a_vote_writes_the_vote_not_the_whole_rollcall(self):
        from services.voting import vote_in, vote_maybe, vote_out
        await self.start_rc()
        with patch("db.update_rollcall") as upd:
            await vote_in(CHAT_ID, 1, "A")
            await vote_out(CHAT_ID, 1, "A")
            await vote_maybe(CHAT_ID, 1, "A")
        upd.assert_not_called()


class TestLiveSyncFirstLook(IntegrationBase):
    async def test_a_change_before_the_first_look_is_drawn(self):
        import live_sync
        from handlers import payment_panel
        live_sync._last_rev.clear()
        with patch.object(payment_panel, "sync_panels", AsyncMock()) as synced, \
             patch.dict(payment_panel._sessions, {(CHAT_ID, 5): payment_panel._PaymentSession(CHAT_ID, [])}, clear=True):
            await live_sync.sync_chat(CHAT_ID)
        synced.assert_awaited()


class TestLeaderboardReuse(IntegrationBase):
    async def _game(self, *users):
        await self.start_rc()
        for u in users:
            await self.vote_in(u)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))

    async def test_one_page_counts_the_board_once_and_a_write_recounts_it(self):
        from services import stats
        await self._game(USERS[0], USERS[1])
        with patch("db._attendance_board", wraps=db._attendance_board) as board:
            stats.group_stats(CHAT_ID)
            stats.leaderboard(CHAT_ID)
            self.assertEqual(board.call_count, 1)
        await self._game(USERS[0])
        self.assertEqual([r["attended"] for r in db.get_leaderboard_by_attendance(CHAT_ID)], [2, 1])

    async def test_a_reader_cannot_change_what_the_next_one_gets(self):
        await self._game(USERS[0])
        db.get_leaderboard_by_attendance(CHAT_ID)[0]["attended"] = 99
        self.assertEqual(db.get_leaderboard_by_attendance(CHAT_ID)[0]["attended"], 1)
