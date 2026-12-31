"""
A group that pays in dollars: the whole dues system, end to end, in cents.

Every amount is stored as a whole number of the currency's smallest unit
(money.py), so a $120.50 game is 12050 everywhere — ledger, fund, closures —
and only reading and showing convert. Rupee groups are untouched (the rest of
the suite runs unchanged on INR).

Real handlers, real SQLite, mocked Telegram.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "rollCall"))

import db
import money
from helpers import IntegrationBase, CHAT_ID, ADMIN_USER, USERS
from mock_helpers import get_mock_bot
from services import dues as dues_svc

A, B, C, D = USERS[0], USERS[1], USERS[2], USERS[3]


class _Dollars(IntegrationBase):

    async def _cmd(self, fn_name, text, user=ADMIN_USER):
        from handlers import dues as h
        await getattr(h, fn_name)(self.msg(text, user))

    async def _usd_group_with_a_closed_game(self):
        await self._cmd("currency_cmd", "/currency USD")
        await self.dues_enable(self.msg("/enable_dues", ADMIN_USER))
        rc = await self.start_rc("Sunday 5s")
        rc.event_fee = "$120.50"
        for u in (A, B, C, D):
            await self.vote_in(u)
        await self.dues_settle_dues(self.msg("/settle_dues 0", ADMIN_USER))

    def _bal(self, user):
        return dues_svc.my_dues(CHAT_ID, user["id"])["balance"]

    def _said(self):
        return "\n".join(self.sent_texts())


class TestDollarLifecycle(_Dollars):

    async def test_currency_is_set_and_sizes_follow_it(self):
        await self._cmd("currency_cmd", "/currency usd")
        self.assertEqual(money.currency_of(CHAT_ID), "USD")
        self.assertEqual(db.get_or_create_chat(CHAT_ID)["dues_round_step"], 100)   # $1
        await self.dues_enable(self.msg("/enable_dues", ADMIN_USER))
        tiers = {t["name"]: t["amount"] for t in db.get_penalty_tiers(CHAT_ID)}
        self.assertEqual(tiers, {"late_short": 500, "late_long": 1000, "ditch": 2000})
        self.assertIn("$5.00 — under 15 min late", self._said())

    async def test_closing_a_game_splits_cents_exactly(self):
        await self._usd_group_with_a_closed_game()
        # $120.50 / 4 = $30.125 → rounded UP to the $1 step = $31.00; the
        # extra 4 × $31 − $120.50 = $3.50 goes to the fund.
        self.assertEqual([self._bal(u) for u in (A, B, C, D)], [3100] * 4)
        self.assertEqual(db.get_fund_balance(CHAT_ID), 350)
        said = self._said()
        self.assertIn("Per head: $31.00", said)
        self.assertIn("Rounding → Treasury Fund Balance: +$3.50", said)
        self.assertNotIn("₹", said)

    async def test_payments_adjustments_import_and_fund_take_cents(self):
        await self._usd_group_with_a_closed_game()
        await self.dues_mark_paid(self.msg(f"/mark_paid {A['first_name']} 31", ADMIN_USER))
        await self.dues_mark_paid(self.msg(f"/mark_paid {B['first_name']} 10.25", ADMIN_USER))
        self.assertEqual((self._bal(A), self._bal(B)), (0, 2075))
        await self._cmd("adjust_dues", f"/adjust_dues {C['first_name']} 12.50 old dues")
        self.assertEqual(self._bal(C), 4350)
        lines = f"/import_dues\n{D['first_name']} -2.25\nNew Guy $7.50 last season"
        await self._cmd("import_dues", lines)
        from handlers import dues as h
        from helpers import make_call
        from services import dues
        from unittest.mock import AsyncMock, patch
        call = make_call("dues_import:" + dues.import_dues(CHAT_ID, h._import_lines(lines), 1, "Admin", preview=True)["check"], ADMIN_USER)
        call.message.reply_to_message.text = lines
        with patch.object(h, "is_chat_admin", AsyncMock(return_value=True)):
            await h.import_dues_callback(call)
        self.assertEqual(self._bal(D), 2875)
        await self.dues_fund_topup(self.msg("/fund_topup 20.25 donations", ADMIN_USER))
        await self.dues_log_expense(self.msg("/log_expense 5.10 balls", ADMIN_USER))
        self.assertEqual(db.get_fund_balance(CHAT_ID), 350 + 2025 - 510)
        # The second payment joined the first one's message (an edit).
        self.assertTrue(any(f"{B['first_name']} — $10.25" in c.args[0] for c in get_mock_bot().edit_message_text.call_args_list))
        said = self._said()
        for shown in ( "$12.50", "Treasury Fund Balance: +$20.25 added", "Treasury Fund Balance: −$5.10", "Now: $18.65"):
            self.assertIn(shown, said)

    async def test_too_many_decimals_are_refused_and_nothing_is_written(self):
        await self._usd_group_with_a_closed_game()
        await self.dues_mark_paid(self.msg(f"/mark_paid {A['first_name']} 10.255", ADMIN_USER))
        self.assertEqual(self._bal(A), 3100)
        self.assertIn("at most 2 decimals", self._said())

    async def test_the_books_still_balance(self):
        import data_audit
        await self._usd_group_with_a_closed_game()
        await self.dues_mark_paid(self.msg(f"/mark_paid {B['first_name']} 10.25", ADMIN_USER))
        self.assertEqual(data_audit.run_chat(CHAT_ID, only=("money",)), {"money": []})

    async def test_currency_cannot_change_once_money_is_recorded(self):
        await self._usd_group_with_a_closed_game()
        await self._cmd("currency_cmd", "/currency INR")
        self.assertEqual(money.currency_of(CHAT_ID), "USD")
        self.assertIn("can't change", self._said())

    async def test_only_an_admin_sets_it(self):
        self.mgr.set_admin_rights(CHAT_ID, True)     # admin-only commands enforced
        get_mock_bot().get_chat_member.return_value.status = "member"
        await self._cmd("currency_cmd", "/currency USD", user=A)
        self.assertEqual(money.currency_of(CHAT_ID), "INR")

    async def test_no_upi_qr_and_any_payment_handle(self):
        await self._cmd("currency_cmd", "/currency EUR")
        await self.dues_set_upi(self.msg("/set_upi revolut.me/club", ADMIN_USER))
        self.assertEqual(db.get_or_create_chat(CHAT_ID)["upi_vpa"], "revolut.me/club")
        await self.dues_enable(self.msg("/enable_dues", ADMIN_USER))
        get_mock_bot().send_photo.reset_mock()
        rc = await self.start_rc("Futsal")
        rc.event_fee = "€60"
        for u in (A, B):
            await self.vote_in(u)
        await self.dues_settle_dues(self.msg("/settle_dues 0", ADMIN_USER))
        import asyncio
        await asyncio.sleep(0.05)       # background sends
        captions = [str(c.kwargs.get("caption", "")) for c in get_mock_bot().send_photo.call_args_list]
        self.assertFalse(any("Scan QR" in c for c in captions), captions)
        self.assertIn("Pay €30.00 game fee to: `revolut.me/club`", self._said())

    async def test_exports_and_recap_show_dollars(self):
        await self._usd_group_with_a_closed_game()
        csv_text = dues_svc.dues_export_csv(CHAT_ID)
        head, first = csv_text.splitlines()[:2]
        self.assertTrue(head.endswith(",currency"))
        self.assertIn(",31.00,owed,", first)
        self.assertTrue(first.endswith(",USD"))
        from services import stats as stats_svc
        r = stats_svc.recap(CHAT_ID, A["id"], A["first_name"])
        self.assertIn("💰 Dues: $31.00 to pay", stats_svc.recap_text(r))


class TestRupeesUnchanged(_Dollars):

    async def test_inr_upi_still_required_and_whole_rupees(self):
        await self.dues_set_upi(self.msg("/set_upi revolut.me/club", ADMIN_USER))
        self.assertIsNone(db.get_or_create_chat(CHAT_ID).get("upi_vpa"))
        self.assertIn("Invalid UPI VPA", self._said())
        await self.dues_enable(self.msg("/enable_dues", ADMIN_USER))
        rc = await self.start_rc("Sunday")
        rc.event_fee = "300"
        for u in (A, B, C):
            await self.vote_in(u)
        await self.dues_settle_dues(self.msg("/settle_dues 0", ADMIN_USER))
        self.assertIn("Per head: ₹100", self._said())
        await self.dues_mark_paid(self.msg(f"/mark_paid {A['first_name']} 50.50", ADMIN_USER))
        self.assertEqual(self._bal(A), 100)
        self.assertIn("whole amount in INR", self._said())


class TestWebCurrency(_Dollars):

    async def test_the_page_is_told_the_currency(self):
        from fastapi.testclient import TestClient
        from api.main import app
        await self._cmd("currency_cmd", "/currency GBP")
        token = db.get_or_create_chat(CHAT_ID).get("group_web_token")
        if not token:
            from services.web import get_group_web_token
            token = get_group_web_token(CHAT_ID)
        page = TestClient(app).get(f"/api/v1/web/group/{token}").json()
        self.assertEqual(page["currency"], {"code": "GBP", "symbol": "£", "decimals": 2})


class TestDollarPanels(_Dollars):

    async def test_payment_and_penalty_panels_show_dollars(self):
        await self._usd_group_with_a_closed_game()
        from handlers.payment_panel import send_payment_panel
        bot = get_mock_bot()
        bot.send_message.reset_mock()
        await send_payment_panel(CHAT_ID)
        kb = bot.send_message.call_args.kwargs["reply_markup"]
        labels = [b.text for b in kb.keyboard]
        self.assertIn(f"{A['first_name']} — $31.00", labels)
        from handlers.penalty_panel import _player_view, _PenaltySession
        import inspect
        tiers = db.get_penalty_tiers(CHAT_ID)
        fields = inspect.signature(_PenaltySession).parameters
        session = _PenaltySession(**{k: v for k, v in dict(
            chat_id=CHAT_ID, rollcall_id=1, title="Sunday 5s", members=[], ghost_eligible=False,
        ).items() if k in fields})
        _text, kb = _player_view(session, tiers[0], tiers)
        tier_labels = " ".join(b.text for b in kb.keyboard)
        self.assertIn("$5.00", tier_labels)
        self.assertNotIn("₹", tier_labels)
