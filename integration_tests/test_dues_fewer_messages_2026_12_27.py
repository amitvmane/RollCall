"""People who paid don't end up with a credit nobody can explain, both surfaces
list the same people, and a game posts one message (owner, 2026-12-27:
a paid-up player still shown as "₹150 cr", "do not spam them")."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import db
from exceptions import duesTooMuch, incorrectParameter
from helpers import CHAT_ID, ADMIN_USER, USERS, make_call
from mock_helpers import get_mock_bot
from services import dues as dues_svc
from test_dues_flow_2026_12_15 import _WebBase, _enable_dues
from test_dues_one_message_2026_12_27 import _Hub

A, B, C = USERS[:3]


def charge(u, amount, kind="adjustment", memo="old"):
    db.add_dues_entry(CHAT_ID, None, u["id"], u["first_name"], kind, amount, memo, 1, "Admin")


def paid(u, amount=None, **kw):
    return dues_svc.mark_paid(CHAT_ID, u["first_name"], 1, "Admin", amount=amount, is_admin=True,
                              known_identity=u["id"], **kw)


def why(u):
    return dues_svc.credit_reason(CHAT_ID, u["id"])


class _Dues(_Hub):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        db.set_system_config(f"dues_reminded:{CHAT_ID}", "")
        self.h._follow_reminder(CHAT_ID, None)
        self.addCleanup(db.set_system_config, f"dues_reminded:{CHAT_ID}", "")
        self.addCleanup(self.h._follow_reminder, CHAT_ID, None)

    def labels(self):
        return list(self.screen()[1])


class TestNoCreditByAccident(_Dues):

    async def test_the_same_payment_twice_is_refused(self):
        charge(A, 150)
        paid(A, 150)
        with self.assertRaises(duesTooMuch) as e:
            paid(A, 150)
        self.assertIn("may already be marked paid", str(e.exception))
        self.assertEqual(self._balance(A["id"]), 0)

    async def test_typed_too_much_says_how_to_record_an_advance(self):
        charge(A, 150)
        self.quiet()
        await self.h.mark_paid(self.msg(f"/paid {A['first_name']} 300", ADMIN_USER))
        self.assertEqual(self._balance(A["id"]), 150)
        self.assertIn("₹150 too much", self.sent_texts()[-1])
        self.assertIn("300 extra", self.sent_texts()[-1])
        await self.h.mark_paid(self.msg(f"/paid {A['first_name']} 300 extra", ADMIN_USER))
        self.assertEqual(self._balance(A["id"]), -150)

    async def test_waiving_more_than_owed_is_refused(self):
        charge(A, 50)
        fund = db.get_fund_balance(CHAT_ID)
        with self.assertRaises(incorrectParameter):
            dues_svc.waive(CHAT_ID, "x", 80, "", 1, "Admin", known_identity=A["id"])
        self.assertEqual((self._balance(A["id"]), db.get_fund_balance(CHAT_ID)), (50, fund))

    async def test_a_reply_with_too_much_asks_then_records(self):
        charge(A, 150)
        await self.tap("dueshub:owe")
        await self.tap(self.button("pay_pick:"))
        await self.tap(self.button("pay_partial:"))
        self.assertIn("They owe ₹150", self.screen()[0])
        await self.pay.payment_partial_reply(self.msg("300", ADMIN_USER))
        self.assertEqual(self._balance(A["id"]), 150)
        self.assertIn("too much", self.screen()[0])
        await self.tap(self.button("pay_extra:"))
        self.assertEqual(self._balance(A["id"]), -150)
        # The same button again must not record it twice.
        await self.tap(f"pay_extra:0:u{A['id']}:300")
        self.assertEqual(self._balance(A["id"]), -150)

    async def test_leaving_the_question_forgets_it(self):
        charge(A, 150)
        await self.tap("dueshub:owe")
        await self.tap(self.button("pay_pick:"))
        await self.tap(self.button("pay_partial:"))
        await self.tap(self.button("pay_back:"))
        self.assertFalse(self.pay._is_payment_reply(self.msg("100", ADMIN_USER)))


class TestRepeatedTaps(_Dues):

    async def test_marking_saving_and_paying_twice_charges_once(self):
        """Tapped again and again while marking penalties: one penalty, one
        payment, nothing left over."""
        rc = await self._ended_game("Turf", "300", USERS[:3])
        fund = db.get_fund_balance(CHAT_ID)
        who = {"_identity": A["id"], "member_name": "User1"}
        for tier in ("ditch", "ditch", "late_short", "ditch", "ditch"):
            dues_svc.save_penalties(CHAT_ID, rc, [(who, tier)], 1, "Admin")
        self.assertEqual((self._balance(A["id"]), db.get_fund_balance(CHAT_ID) - fund), (200, 200))
        await self.tap("dueshub:owe")
        full = f"pay_full:0:u{A['id']}"
        for _ in range(3):
            await self.tap(full)
        self.assertEqual(self._balance(A["id"]), 0)

    async def test_clearing_a_credit_that_was_never_paid(self):
        """Charged twice, both marked paid, one charge taken off: /adjust_dues
        with the credit's amount brings it to zero and leaves the fund alone."""
        charge(A, 300)
        paid(A)
        charge(A, -150)
        fund = db.get_fund_balance(CHAT_ID)
        await self.h.adjust_dues(self.msg("/adjust_dues User1 150 correction", ADMIN_USER))
        self.assertEqual((self._balance(A["id"]), db.get_fund_balance(CHAT_ID)), (0, fund))


class TestRenamedAfterTheGame(_Dues):
    """Owner's group, 2026-12-27: a guest renamed after their game was charged
    the same penalty twice when the list was saved again, and their stats card
    (and the nightly audit) said they didn't exist."""
    NEW = "Mohn ( Boss Friend )"

    async def game(self):
        rc = await self.start_rc("Turf")
        rc.event_fee = "300"
        rc.save()
        for u in (A, B):
            await self.vote_in(u)
        await self.set_in_for(self.msg("/sif Mohn", ADMIN_USER))
        rc_id = rc.id
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        return rc_id

    def penalty(self, rc, tier):
        return dues_svc.save_penalties(CHAT_ID, rc, [({"_identity": "Mohn", "member_name": "Mohn"}, tier)], 1, "Admin")

    async def check(self, rc, balance):
        import data_audit
        fund = db.get_fund_balance(CHAT_ID)
        self.assertEqual(balance(), 200)
        self.assertIsNone(self.penalty(rc, "ditch")["announcement"])          # saved again: nothing
        self.assertEqual((balance(), db.get_fund_balance(CHAT_ID)), (200, fund))
        self.assertTrue(self.penalty(rc, None)["removed"])
        self.assertEqual((balance(), db.get_fund_balance(CHAT_ID)), (0, fund - 200))
        self.assertEqual({k: v for k, v in data_audit.run_chat(CHAT_ID).items() if v}, {})

    async def test_guest_renamed(self):
        from services import rename, stats
        rc = await self.game()
        self.penalty(rc, "ditch")
        await rename.rename(CHAT_ID, self.NEW, guest="Mohn", admin_user_id=1, admin_name="Admin")
        await self.check(rc, lambda: db.get_dues_balance(CHAT_ID, member_name=self.NEW))
        for name in (self.NEW, "Mohn", self.NEW.lower()):
            self.assertEqual(stats.proxy_stats(CHAT_ID, name)["sessions_attended"], 1, name)
        self.assertFalse(db.find_proxy_in_chat(CHAT_ID, "Nobody"))

    async def test_guest_merged_into_a_member(self):
        rc = await self.game()
        self.penalty(rc, "ditch")
        db.upsert_chat_member(CHAT_ID, C["id"], "User3")
        from services import identity
        identity.link_identities(CHAT_ID, "Mohn", canonical_user_id=C["id"], admin_user_id=1, admin_name="Admin")
        await self.check(rc, lambda: self._balance(C["id"]))

    async def test_member_renamed(self):
        from services import rename
        rc = await self.game()
        who = {"_identity": A["id"], "member_name": "User1"}
        dues_svc.save_penalties(CHAT_ID, rc, [(who, "ditch")], 1, "Admin")
        await rename.rename(CHAT_ID, "Ace", user_id=A["id"], admin_user_id=1, admin_name="Admin")
        dues_svc.save_penalties(CHAT_ID, rc, [({**who, "member_name": "Ace"}, "ditch")], 1, "Admin")
        self.assertEqual(self._balance(A["id"]), 200)


class TestAmountOnTheButton(_Dues):
    """A person's screen left open while a new game was charged: the button
    still says the old amount, and used to record the new one."""

    async def test_out_of_date_records_nothing_then_works(self):
        charge(A, 100)
        await self.tap("dueshub:owe")
        await self.tap(self.button("pay_pick:"))
        charge(A, 100)
        full = f"pay_full:0:u{A['id']}"
        await self.tap(full)
        self.assertEqual(self._balance(A["id"]), 200)
        self.assertIn("Not recorded", self.alert())
        self.assertIn("owes ₹200", self.screen()[0])
        await self.tap(full)
        self.assertEqual(self._balance(A["id"]), 0)

    async def test_paid_meanwhile_by_someone_else(self):
        charge(A, 100)
        await self.tap("dueshub:owe")
        await self.tap(self.button("pay_pick:"))
        paid(A)
        self.quiet()
        await self.tap(f"pay_full:0:u{A['id']}")
        self.assertEqual(self._balance(A["id"]), 0)
        self.assertEqual(self.sent_count(), 0, "no error posted in the group")

    async def test_many_credits_stay_under_telegrams_limit(self):
        for i in range(30):
            db.add_dues_entry(CHAT_ID, None, 9000 + i, "A fairly long player name", "adjustment", -100,
                              "a long note about why this was recorded " * 4, 1, "Admin")
        session = self.pay._PaymentSession(chat_id=CHAT_ID, balances=[])
        text, _kb = self.pay._list_now(session)
        self.assertLess(len(text), 3000)
        self.assertIn("+22 more in credit", text)


class TestCreditIsExplained(_Dues):

    async def test_reasons(self):
        charge(A, 150)
        paid(A, 300, allow_extra=True)
        self.assertIn("paid ₹300 when ₹150 was owed", why(A))
        rc = await self._ended_game("Turf", "300", USERS[:3])
        dues_svc.save_penalties(CHAT_ID, rc, [({"_identity": B["id"], "member_name": "User2"}, "ditch")], 1, "Admin")
        paid(B)
        res = dues_svc.save_penalties(CHAT_ID, rc, [({"_identity": B["id"], "member_name": "User2"}, None)], 1, "Admin")
        self.assertIn("ditch penalty", why(B))
        self.assertIn("came off after they paid", why(B))
        self.assertIn("in credit", res["announcement"])
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        paid(C)
        dues_svc.cancel_game_credit(CHAT_ID, rc, 1, "Admin")
        self.assertIn("Turf was reversed after they paid", why(C))
        charge(C, 500)
        self.assertEqual(why(C), "")                      # owes again: nothing to explain

    async def test_a_paid_penalty_changed_to_a_smaller_one_says_the_real_credit(self):
        rc = await self._ended_game("Turf", "300", USERS[:3])
        who = {"_identity": A["id"], "member_name": "User1"}
        dues_svc.save_penalties(CHAT_ID, rc, [(who, "ditch")], 1, "Admin")
        paid(A)
        res = dues_svc.save_penalties(CHAT_ID, rc, [(who, "late_short")], 1, "Admin")
        left = -self._balance(A["id"])
        self.assertLess(left, 200)
        self.assertIn(f"now ₹{left} in credit", res["announcement"])

    async def test_telegram_lists_whoever_the_web_does(self):
        charge(A, 150)
        paid(A, 300, allow_extra=True)
        charge(B, 100)
        await self.tap("dueshub:home")
        self.assertIn("In credit: User1 ₹150", self.screen()[0])
        await self.tap("dueshub:ledger")
        self.assertIn("paid ₹300 when ₹150 was owed", self.screen()[0])
        await self.tap("dueshub:owe")
        self.assertIn("User1: ₹150 in credit", self.screen()[0])
        self.assertTrue(any("User1" in x for x in self.labels()))

    async def test_paid_back(self):
        charge(A, 150)
        paid(A, 300, allow_extra=True)
        await self.tap("dueshub:owe")
        await self.tap(f"pay_pick:0:u{A['id']}:h")
        self.assertIn("paid ₹300 when ₹150 was owed", self.screen()[0])
        await self.tap(self.button("pay_gave:"))
        self.assertEqual(self._balance(A["id"]), 0)
        await self.tap(f"pay_gave:0:u{A['id']}")            # a second tap changes nothing
        self.assertEqual(self._balance(A["id"]), 0)
        with self.assertRaises(incorrectParameter):
            dues_svc.pay_back(CHAT_ID, "x", 1, "Admin", known_identity=A["id"])

    async def test_paying_back_keeps_the_collector_right(self):
        rc = await self._ended_game("Turf", "300", USERS[:3])
        dues_svc.set_collector(CHAT_ID, "", True, 1, "Admin", rollcall_id=rc, known_identity=B["id"])
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        self.assertEqual(self._balance(B["id"]), -200)      # own share 100, paid the ground 300
        paid(A, 250, allow_extra=True)                      # handed B ₹150 too much
        self.assertEqual((self._balance(A["id"]), self._balance(B["id"])), (-150, 50))
        dues_svc.pay_back(CHAT_ID, "x", 1, "Admin", known_identity=A["id"])
        self.assertEqual((self._balance(A["id"]), self._balance(B["id"])), (0, -100))
        paid(C)
        self.assertEqual(self._balance(B["id"]), 0)
        import data_audit
        self.assertEqual(data_audit.check_money(CHAT_ID), [])


class TestOnePostPerGame(_Dues):

    async def settle(self, title="Turf"):
        rc = await self._ended_game(title, "300", USERS[:3])
        res = await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        self.quiet()
        get_mock_bot().send_photo.reset_mock()
        await self.h._finish_settle_dues(CHAT_ID, res)
        return rc

    async def test_one_message_and_members_can_pay_from_it(self):
        rc = await self.settle()
        self.assertEqual((self.sent_count(), get_mock_bot().send_photo.call_count), (1, 0), self.sent_texts())
        text = self.sent_texts()[0]
        for part in ("Game closed: *Turf*", "Per head: ₹100", "group@okaxis", "Who still owes"):
            self.assertIn(part, text)
        (_c, mid), = self.pay._sessions
        await self.tap(f"duespay:me:{rc}", user=A, mid=mid)
        self.assertIn("You owe ₹100", self.alert())
        await self.tap(f"duespay:paid:{rc}", user=A, mid=mid)      # asks first
        self.assertEqual(self._balance(A["id"]), 100)
        await self.tap(f"duespay:paid:{rc}", user=A, mid=mid)
        self.assertEqual((self._balance(A["id"]), self._balance(B["id"])), (0, 100))
        self.assertIn("Game closed", self.screen()[0])             # the sums stay on top
        self.assertNotIn("User1 —", " ".join(self.labels()))
        await self.tap(f"duespay:paid:{rc}", user=A, mid=mid)
        self.assertEqual(self._balance(A["id"]), 0)

    async def test_self_paid_off_means_ask_an_admin(self):
        rc = await self.settle()
        db.update_chat_settings(CHAT_ID, dues_self_paid_mode="off")
        for _ in range(2):
            await self.tap(f"duespay:paid:{rc}", user=A)
        self.assertEqual(self._balance(A["id"]), 100)

    async def test_qr_once(self):
        rc = await self.settle()
        for u in (A, B):
            await self.tap(f"duespay:qr:{rc}", user=u)
        self.assertEqual(get_mock_bot().send_photo.call_count, 1)
        await self.tap("duespay:qr:999999", user=A)               # made-up game
        self.assertEqual(get_mock_bot().send_photo.call_count, 1)

    async def test_a_qr_for_fines_too_when_they_go_elsewhere(self):
        rc = await self.settle()
        (_c, mid), = self.pay._sessions
        text = self.sent_texts()[0]
        for upi in ("group@okaxis", "fund@okaxis"):             # both addresses in words first
            self.assertIn(upi, text)
        with patch("utils.card_gen.qr_png", return_value=b"") as qr:
            for _ in range(2):
                await self.tap(f"duespay:qrf:{rc}", user=A, mid=mid)
            self.assertEqual([c.args for c in qr.call_args_list], [("fund@okaxis", None)])
            self.assertIn("📱 Game QR", self.labels())
            self.assertNotIn("📱 Fines QR", self.labels())
            db.update_chat_settings(CHAT_ID, treasury_upi=None)
            await self.pay.sync_panels(CHAT_ID)
            self.assertIn("📱 Show QR code", self.labels())      # one address, one button

    async def _restart(self):
        self.pay._sessions.clear()
        self.pay.restore_posts()

    async def test_web_payments_reach_the_post_after_a_restart(self):
        await self.settle()
        (key), = self.pay._sessions
        await self._restart()
        self.assertEqual(list(self.pay._sessions), [key])
        self.quiet()
        paid(A)                                                 # the web page's own function
        await self.pay.sync_panels(CHAT_ID)
        args = get_mock_bot().edit_message_text.call_args.args
        self.assertEqual(args[1:3], key)
        self.assertIn("Who still owes* — 2", args[0])
        self.assertNotIn("User1 —", " ".join(self.labels()))
        n = get_mock_bot().edit_message_text.call_count
        await self.pay.sync_panels(CHAT_ID)                     # nothing changed: no edit
        self.assertEqual((get_mock_bot().edit_message_text.call_count, self.sent_count()), (n, 0))

    async def test_every_correction_reaches_the_post(self):
        rc = await self.settle()
        await self._restart()

        async def post():
            await self.pay.sync_panels(CHAT_ID)
            return self.screen()[0]
        dues_svc.set_collector(CHAT_ID, "", False, 1, "Admin", rollcall_id=rc, known_identity=B["id"],
                               collector_upi="bb@okaxis")
        text = await post()
        self.assertIn("Collector: User2", text)
        self.assertIn("game fee to: `bb@okaxis`", text)
        charge(A, 50)
        await post()
        self.assertIn("User1 — ₹100", self.labels())             # this game; the rest is behind a button
        self.assertIn("📜 Past dues: 1 person, ₹50", self.labels())
        db.update_chat_settings(CHAT_ID, treasury_upi="new@okaxis")
        self.assertIn("new@okaxis", await post())
        dues_svc.cancel_game_credit(CHAT_ID, rc, 1, "Admin")
        self.assertIn("settlement was reversed", await post())

    async def test_a_deleted_post_is_posted_again_with_todays_dues(self):
        await self.settle()
        bot = get_mock_bot()
        old = bot.edit_message_text.side_effect
        for why, posts in (("Bad Gateway", 0), ("Bad Request: message to edit not found", 1)):
            self.quiet()
            paid(A) if posts else paid(B)
            bot.edit_message_text.side_effect = Exception(why)
            try:
                await self.pay.sync_panels(CHAT_ID)
            finally:
                bot.edit_message_text.side_effect = old
            self.assertEqual(self.sent_count(), posts, why)
        self.assertIn("Who still owes* — 1", self.sent_texts()[0])

    async def test_deleted_before_a_restart_is_not_brought_back(self):
        await self.settle()
        await self._restart()
        self.quiet()
        bot = get_mock_bot()
        old = bot.edit_message_text.side_effect
        bot.edit_message_text.side_effect = Exception("Bad Request: message to edit not found")
        try:
            await self.pay.sync_panels(CHAT_ID)
        finally:
            bot.edit_message_text.side_effect = old
        await self._restart()
        self.assertEqual((self.sent_count(), len(self.pay._sessions)), (0, 0))

    async def test_an_older_post_keeps_its_sums_and_drops_the_list(self):
        await self.settle("First")
        await self.settle("Second")
        self.assertEqual(len(self.pay._sessions), 1)
        text = self.screen()[0]
        self.assertIn("First", text)
        self.assertNotIn("Who still owes", text)

    async def test_the_post_works_after_a_restart(self):
        rc = await self.settle()
        key, = self.pay._sessions
        session = self.pay._sessions[key]
        _t, kb = self.pay._list_view(session)
        self.pay._sessions.clear()
        call = make_call(f"pay_pick:0:u{A['id']}:{rc}", ADMIN_USER, message_id=key[1])
        rows = [r if isinstance(r, (list, tuple)) else [r] for r in kb.keyboard]
        call.message.reply_markup = SimpleNamespace(keyboard=rows)
        await self.pay.payment_panel_callback(call)
        self.assertIn("Game closed", self.screen()[0])
        self.assertIn("User1", self.screen()[0])

    async def test_shh_still_records_the_settlement(self):
        from rollcall_manager import manager
        manager.set_shh_mode(CHAT_ID, True)
        try:
            await self.settle()
            self.assertEqual(self.sent_count(), 1)
            self.assertIn("Game closed", self.sent_texts()[0])
        finally:
            manager.set_shh_mode(CHAT_ID, False)

    async def test_corrected_penalties_stay_in_one_post(self):
        rc = await self._ended_game("Turf", "300", USERS[:3])
        self.quiet()
        for tier in ("ditch", None):
            res = dues_svc.save_penalties(
                CHAT_ID, rc, [({"_identity": A["id"], "member_name": "User1"}, tier)], 1, "Admin")
            await self.pen.post_penalties(CHAT_ID, rc, res["announcement"])
        self.assertEqual(self.sent_count(), 1)
        text = get_mock_bot().edit_message_text.call_args.args[0]
        self.assertIn("Taken off: User1", text)
        self.assertIn("*ditch*", text)                       # the first charge is still there


class TestTheAmountOnScreenDecides(_Dues):
    """Owner, 2026-12-27: "This was out of date, so nothing was recorded"."""

    async def tap_shown(self, starts, kb):
        """Tap a button of a message as Telegram reports it: with its keyboard."""
        rows = [r if isinstance(r, (list, tuple)) else [r] for r in kb.keyboard]
        data = next(b.callback_data for r in rows for b in r if b.callback_data.startswith(starts))
        call = make_call(data, ADMIN_USER, message_id=4242)
        call.message.reply_markup = SimpleNamespace(keyboard=rows)
        await self.pay.payment_panel_callback(call)

    async def open_person(self):
        await self.tap("dueshub:owe")
        await self.tap(self.button("pay_pick:"))
        return self.last_edited_markup()

    async def test_a_restart_alone_refuses_nothing(self):
        charge(A, 150)
        kb = await self.open_person()
        self.pay._sessions.clear()
        await self.tap_shown("pay_full:", kb)
        self.assertEqual(self._balance(A["id"]), 0)

    async def test_a_changed_amount_is_refused_and_says_the_new_one(self):
        charge(A, 150)
        kb = await self.open_person()
        charge(A, 50)
        await self.tap_shown("pay_full:", kb)
        self.assertEqual(self._balance(A["id"]), 200)
        self.assertIn("now owes ₹200", self.alert())
        self.assertLessEqual(len(self.alert()), 200)
        await self.tap_shown("pay_full:", self.last_edited_markup())
        self.assertEqual(self._balance(A["id"]), 0)

    async def test_an_open_person_follows_changes_made_elsewhere(self):
        charge(A, 150)
        await self.open_person()
        charge(A, 50)
        await self.pay.sync_panels(CHAT_ID)
        self.assertIn("owes ₹200", self.screen()[0])
        await self.tap_shown("pay_full:", self.last_edited_markup())      # no refusal
        self.assertEqual(self._balance(A["id"]), 0)
        charge(B, 90)
        await self.open_person()
        paid(B)                                                            # paid on the web
        await self.pay.sync_panels(CHAT_ID)
        self.assertIn("everyone has paid", self.screen()[0])


class TestReminder(_Dues):

    def posts(self):
        return [(c.args[0], c.args[1]) for c in get_mock_bot().send_message.call_args_list]

    async def test_everyone_tagged_once_and_nobody_messaged(self):
        rc = await self._ended_game("Turf", "300", USERS[:3])
        dues_svc.set_collector(CHAT_ID, "", False, 1, "Admin", rollcall_id=rc, known_identity=C["id"], collector_upi="cc@okaxis")
        dues_svc.save_penalties(CHAT_ID, rc, [({"_identity": A["id"], "member_name": "User1"}, "ditch")], 1, "Admin")
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        self.quiet()
        r = await self.h.send_dues_reminder(CHAT_ID)
        await asyncio.sleep(0.05)
        self.assertTrue(r["sent"])
        (cid, text), = self.posts()                 # one message, in the group
        self.assertEqual(cid, CHAT_ID)
        for u in (A, B, C):
            self.assertEqual(text.count(f"tg://user?id={u['id']})"), 1, text)
        self.assertIn("cc@okaxis", text)
        self.assertIn("Pay User3 · `cc@okaxis`", text)
        fines = text.split("Pay the treasury (fines) · `fund@okaxis`")[1]     # its own amount, its own address
        self.assertIn("User1 ₹200", fines)
        self.assertNotIn("₹100", fines.split("💳")[0])         # the collector's own share isn't a fine
        await self.tap(f"duespay:me:{rc}", user=A)
        self.assertIn("₹200 → the treasury (fines): fund@okaxis", self.alert())
        self.assertLessEqual(len(self.alert()), 200)

    async def test_an_old_balance_is_not_called_a_fine(self):
        charge(A, 100)
        self.assertIn("Pay the group · `group@okaxis`", dues_svc.remind_dues(CHAT_ID)["announcement"])

    async def test_extra_comes_off_the_next_game(self):
        """Owner: "none donates" — extra paid is settled in later games."""
        charge(A, 150)
        await self.h.mark_paid(self.msg("/mark_paid User1 180 fund extra", ADMIN_USER))
        for left in (70, 170):                                  # ₹30 kept, then ₹100 a game
            rc = await self._ended_game("Turf", "300", USERS[:3])
            await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
            self.assertEqual(self._balance(A["id"]), left)
            self.assertEqual(sum(p["amount"] for p in dues_svc.payees(CHAT_ID, A["id"])), left)

    async def test_not_twice_in_a_day_and_the_weekly_one_waits_its_turn(self):
        charge(A, 100)
        self.quiet()
        self.assertTrue((await self.h.send_dues_reminder(CHAT_ID))["sent"])
        self.assertFalse((await self.h.send_dues_reminder(CHAT_ID))["sent"])
        await self.h.remind_dues(self.msg("/remind_dues", ADMIN_USER))
        self.assertIn("Nobody is pinged twice", self.sent_texts()[-1])
        ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=20)
        db.set_system_config(f"dues_reminded:{CHAT_ID}", ago.isoformat())
        self.assertFalse((await self.h.send_dues_reminder(CHAT_ID, weekly=True))["sent"])
        self.assertTrue((await self.h.send_dues_reminder(CHAT_ID))["sent"])

    async def _reminded(self):
        """Three people owe and were reminded; returns the post's id."""
        import live_sync
        live_sync._last_rev.clear()
        for u, amount in ((A, 100), (B, 200), (C, 300)):
            charge(u, amount)
        self.quiet()
        await self.h.send_dues_reminder(CHAT_ID)
        get_mock_bot().edit_message_text.reset_mock()
        return self.h._reminders[CHAT_ID][0]

    async def _edits(self):
        """What the next pass changes on a reminder: [(message id, text, buttons)].
        (Live messages of earlier tests may be redrawn in the same pass.)"""
        import live_sync
        edits = get_mock_bot().edit_message_text
        edits.reset_mock()
        await live_sync.sync_chat(CHAT_ID)
        return [(c.args[2], c.args[0], c.kwargs["reply_markup"]) for c in edits.call_args_list
                if "Dues reminder" in c.args[0] or "Everyone is settled up" in c.args[0]]

    async def test_whoever_pays_comes_off_the_reminder(self):
        mid = await self._reminded()
        self.assertEqual(await self._edits(), [])                # nothing changed yet
        sent = self.sent_count()
        paid(A)                                                  # as the web page or /mark_paid does
        (m, text, kb), = await self._edits()
        self.assertEqual(m, mid)
        self.assertNotIn("User1", text)
        self.assertIn("2 people owe ₹500", text)
        self.assertIn("User2](tg://user?id=", text)
        self.assertTrue(self._buttons_of(kb))
        paid(B, 50)
        (_, text, _), = await self._edits()                      # a part payment: what is left
        self.assertIn("₹150", text)
        paid(B)
        dues_svc.waive(CHAT_ID, C["first_name"], 300, "ok", 1, "Admin", known_identity=C["id"])
        (_, text, kb), = await self._edits()
        self.assertIn("Everyone is settled up", text)
        self.assertEqual(self._buttons_of(kb), [])
        charge(A, 100)
        self.assertEqual(await self._edits(), [])                # done with; the next reminder is its own
        self.assertEqual(self.sent_count(), sent)                # edits only: nobody pinged again

    def _buttons_of(self, kb):
        from bot_state import markup_sig
        return [x for x in ("duespay:paid", "duespay:me") if x in markup_sig(kb)]

    async def test_only_the_latest_reminder_is_followed_also_after_a_restart(self):
        first = await self._reminded()
        db.set_system_config(f"dues_reminded:{CHAT_ID}", "")
        await self.h.send_dues_reminder(CHAT_ID)
        second = self.h._reminders[CHAT_ID][0]
        self.assertNotEqual(first, second)
        self.h._reminders.clear()                                # restart
        paid(A)
        self.h.restore_reminders()
        (m, text, _), = await self._edits()
        self.assertEqual(m, second)
        self.assertNotIn("User1", text)

    async def test_a_deleted_reminder_is_not_posted_again(self):
        await self._reminded()
        sent = self.sent_count()
        paid(A)
        with patch.object(get_mock_bot(), "edit_message_text", side_effect=Exception("message to edit not found")):
            await self.h.sync_reminder(CHAT_ID)
        self.assertNotIn(CHAT_ID, self.h._reminders)
        self.h.restore_reminders()
        self.assertNotIn(CHAT_ID, self.h._reminders)
        self.assertEqual(self.sent_count(), sent)

    async def test_nobody_owes_nothing_sent(self):
        self.quiet()
        self.assertEqual((await self.h.send_dues_reminder(CHAT_ID))["owed"], 0)
        self.assertEqual(self.sent_count(), 0)

    async def test_a_guest_is_shown_with_who_brought_them(self):
        db.upsert_chat_member(CHAT_ID, A["id"], "User1")
        db.add_dues_entry(CHAT_ID, None, None, "Mohan", "share", 100, f"owner:{A['id']}:User1", 1, "Admin")
        text = dues_svc.remind_dues(CHAT_ID)["announcement"]
        self.assertIn(f"Mohan (guest of [User1](tg://user?id={A['id']}))", text)

    async def test_first_time_dues_comes_with_the_weekly_reminder(self):
        db.get_or_create_chat(-100777)
        dues_svc.enable(-100777)
        self.assertTrue(dues_svc.get_dues_settings(-100777)["weekly_nudge"])
        dues_svc.set_weekly(-100777, "nudge", False, 1, "Admin")
        db.update_chat_settings(-100777, dues_enabled=0)
        dues_svc.enable(-100777)                              # switched off stays off
        self.assertFalse(dues_svc.get_dues_settings(-100777)["weekly_nudge"])

    async def test_only_our_own_pin_notice_is_removed(self):
        bot = get_mock_bot()
        bot.delete_message.reset_mock()
        self.h._settle_nudge_msgs[(CHAT_ID, 5)] = 777
        try:
            for pinned in (111, 777):
                m = self.msg("", ADMIN_USER)
                m.pinned_message = SimpleNamespace(message_id=pinned)
                await self.h.tidy_pin_notice(m)
        finally:
            self.h._settle_nudge_msgs.clear()
        self.assertEqual(bot.delete_message.call_count, 1)


class TestWeb(_WebBase):

    def setUp(self):
        super().setUp()
        _enable_dues()

    async def test_stale_page_cannot_pay_twice_and_credit_is_explained(self):
        charge(A, 150)
        body = {"member_name": "x", "user_id": A["id"], "amount": 150}
        self.assertEqual(self.post("/mark-paid", body).status_code, 200)
        self.assertEqual(self.post("/mark-paid", body).status_code, 409)
        self.assertEqual(self._balance(A["id"]), 0)
        self.assertEqual(self.post("/mark-paid", {**body, "allow_extra": True}).status_code, 200)
        row = next(b for b in self.get("/summary").json()["balances"] if b["user_id"] == A["id"])
        self.assertEqual(row["balance"], -150)
        self.assertIn("was owed", row["why"])
        self.assertEqual(self.post("/pay-back", {"user_id": A["id"]}).status_code, 200)
        self.assertEqual(self._balance(A["id"]), 0)
        self.assertEqual(self.post("/pay-back", {"user_id": A["id"]}).status_code, 422)
        self.assertEqual(self.post("/pay-back", {"user_id": 424242}).status_code, 404)

    async def test_pay_back_is_for_admins(self):
        charge(A, -150)
        member = get_mock_bot().get_chat_member.return_value
        was, member.status = member.status, "member"
        try:
            r = self.post("/pay-back", {"user_id": A["id"]}, uid=B["id"])
        finally:
            member.status = was
        self.assertEqual((r.status_code, self._balance(A["id"])), (403, -150))

    async def test_settle_refuses_a_share_nobody_saw(self):
        rc = await self._ended_game("Turf", "300", USERS[:3])
        dues_svc.set_game_fee(CHAT_ID, rc, "600", 1, "Admin")
        r = self.post("/close-game", {"rollcall_id": rc, "subsidy": 0, "per_head": 100})
        self.assertEqual((r.status_code, db.get_game_closure(rc)), (409, None), r.text)
        with patch("handlers.dues._finish_settle_dues"):
            r = self.post("/close-game", {"rollcall_id": rc, "subsidy": 0, "per_head": 200})
        self.assertEqual(r.status_code, 200, r.text)
