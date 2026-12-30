"""A payment always says who got it: the collector, or Treasury Fund Balance
(owner, 2026-12-31), over several settled games and their past dues."""
from unittest.mock import AsyncMock, patch

import db
from helpers import ADMIN_USER, CHAT_ID, USERS, IntegrationBase, make_call
from mock_helpers import get_mock_bot
from services import dues

FUND = "Treasury Fund Balance"
AMIT, Q, R = USERS[:3]


class TestWhoGotIt(IntegrationBase):
    def setUp(self):
        self.enterContext(patch("money.EXACT", True))
        super().setUp()
        from handlers import payment_panel
        self.pay = payment_panel
        payment_panel._sessions.clear()
        payment_panel._receipts.clear()
        db.set_system_config(f"dues_receipt:{CHAT_ID}", "")
        self.enterContext(patch.object(payment_panel, "is_chat_admin", AsyncMock(return_value=True)))
        for u in (AMIT, Q, R):
            db.upsert_chat_member(CHAT_ID, u["id"], u["first_name"])

    async def game(self, title, upi="amit@upi", fund="fund@upi", fine=None):
        dues.enable(CHAT_ID)
        db.update_chat_settings(CHAT_ID, upi_vpa="club@upi", treasury_upi=fund)
        if not db.get_penalty_tiers(CHAT_ID):
            dues.seed_default_penalty_tiers(CHAT_ID)
        await self.start_rc(title)
        for u in (AMIT, Q, R):
            await self.vote_in(u)
        rc = self.rc(0).id
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        dues.set_game_fee(CHAT_ID, rc, "30", 1, "Admin")
        tier = db.get_penalty_tiers(CHAT_ID)[0]
        self.fine = tier["amount"]
        for u in fine or ():
            dues.charge_tier(CHAT_ID, rc, tier["name"], [{"_identity": u["id"], "member_name": u["first_name"]}], 1, "Admin")
        dues.set_collector(CHAT_ID, "x", True, 1, "Admin", rollcall_id=rc, known_identity=AMIT["id"])
        if upi:
            dues.set_collector(CHAT_ID, "x", True, 1, "Admin", rollcall_id=rc, known_identity=AMIT["id"], collector_upi=upi)
        await dues.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        return rc

    def paid(self, u, **kw):
        return dues.mark_paid(CHAT_ID, u["first_name"], 1, "Amit", is_admin=True, known_identity=u["id"], **kw)

    async def test_ground_then_fine_each_says_where(self):
        await self.game("Turf", fine=[Q])
        name = Q["first_name"]
        first = self.paid(Q, amount=1000)
        self.assertEqual(first["receipt"], f"✅ {name} — ₹10 to {AMIT['first_name']}, noted by Amit")
        second = self.paid(Q)
        self.assertIn(f"to {FUND}, noted by Amit", second["receipt"])
        self.assertEqual(second["went_to"], f"to {FUND}")
        said = [dues.entry_text(e, CHAT_ID) for e in db.get_dues_entries(CHAT_ID, user_id=Q["id"], limit=9)
                if e["entry_type"] == "payment"]
        self.assertTrue(any(FUND in t for t in said) and any("collected by" in t for t in said), said)

    async def test_both_in_one_are_two_lines_also_at_one_address(self):
        for fund in ("fund@upi", None):                     # None: fines go where the ground share goes
            with self.subTest(fund=fund):
                await self.game("Turf", upi=None, fund=fund, fine=[Q])
                r = self.paid(Q)
                lines = r["receipt"].split("\n")
                self.assertEqual(len(lines), 2, r["receipt"])
                self.assertIn(f"₹10 to {AMIT['first_name']}, noted", lines[0])
                self.assertIn(f"{self.money(self.fine)} to {FUND}, noted", lines[1])
                self.assertEqual(db.get_dues_balance(CHAT_ID, user_id=Q["id"]), 0)
                # Amit paid the ground (₹30, own share ₹10): Q's ₹10 is his, the fine isn't.
        self.assertEqual(db.get_dues_balance(CHAT_ID, user_id=AMIT["id"]), -2 * 1000)

    def money(self, n):
        import money
        return money.fmt(CHAT_ID, n)

    async def test_the_payments_post_counts_each_line(self):
        await self.game("Turf", fine=[Q, R])
        await self.pay.post_payment(CHAT_ID, self.paid(Q))
        await self.pay.post_payment(CHAT_ID, self.paid(R, amount=1000))
        text = next(c.args[0] for c in reversed(get_mock_bot().edit_message_text.call_args_list)
                    if "Payments" in c.args[0])
        self.assertIn(f"— 3, {self.money(2000 + self.fine)} in all", text)
        self.assertEqual(text.count("✅"), 3)

    def view(self, u, game=None):
        s = self.pay._PaymentSession(chat_id=CHAT_ID, balances=[], game=game)
        self.pay._list_now(s)
        i = next(i for i, b in enumerate(s.balances) if b["user_id"] == u["id"])
        text, kb = self.pay._player_action_view(s, i)
        buttons = [b for row in self.pay.kb_rows(kb) for b in row]
        return text, [b.text for b in buttons], [b.callback_data for b in buttons], s, kb

    async def test_ground_clear_leaves_only_the_fund_to_tap(self):
        rc = await self.game("Turf", fine=[Q])
        text, labels, _, _, _ = self.view(Q, rc)
        self.assertIn("Who received it?", text)
        self.assertTrue(any(AMIT["first_name"] in x for x in labels) and any(FUND in x for x in labels), labels)
        self.paid(Q, amount=1000)
        text, labels, datas, s, kb = self.view(Q, rc)
        self.assertIn("Ground fee is clear", text)
        self.assertIn(f"🏦 {self.money(self.fine)} → {FUND}", labels)
        self.assertFalse([x for x in labels if AMIT["first_name"] in x], labels)
        self.pay._sessions[(CHAT_ID, 77)] = s
        call = make_call(datas[0], ADMIN_USER, message_id=77)
        call.message.reply_markup = kb
        await self.pay.payment_panel_callback(call)
        self.assertEqual(db.get_dues_balance(CHAT_ID, user_id=Q["id"]), 0)
        self.assertTrue(any(f"to {FUND}, noted by" in t for t in self.sent_texts()), self.sent_texts()[-2:])

    async def test_several_settled_games_and_past_dues_by_game(self):
        """Three games, fines on two: the newest post is about the newest game,
        the older ones open one by one, and each payment lands on its own."""
        games = [await self.game(t, fine=f) for t, f in (("One", [Q]), ("Two", []), ("Three", [Q, R]))]
        left = {g["rollcall_id"]: (g["share"], g["fines"]) for g in dues.by_game(CHAT_ID, Q["id"])}
        self.assertEqual(left, {games[0]: (1000, self.fine), games[1]: (1000, 0), games[2]: (1000, self.fine)})
        self.assertIn("Game closed: *Three on ", next(t for t in reversed(
            [dues.closed_text(CHAT_ID, db.get_game_closure(g)) for g in games])))
        # Two: ground only, so only Amit is owed. One: both.
        r = self.paid(Q, game=games[1])
        self.assertEqual(r["went_to"], f"to {AMIT['first_name']}")
        r = self.paid(Q, game=games[0])
        self.assertEqual(r["went_to"], f"₹10 to {AMIT['first_name']} + {self.money(self.fine)} to {FUND}")
        left = {g["rollcall_id"]: (g["share"], g["fines"]) for g in dues.by_game(CHAT_ID, Q["id"])}
        self.assertEqual(left, {games[2]: (1000, self.fine)})
        self.assertEqual({g["rollcall_id"] for g in dues.by_game(CHAT_ID, R["id"])}, set(games))
        # Everything R owes, in one go: the grounds to Amit, the fine to the fund.
        r = self.paid(R)
        self.assertEqual(r["went_to"], f"₹30 to {AMIT['first_name']} + {self.money(self.fine)} to {FUND}")
        self.assertEqual(dues.by_game(CHAT_ID, R["id"]), [])

    async def test_said_by_the_member_too(self):
        await self.game("Turf", fine=[Q])
        r = dues.self_paid(CHAT_ID, Q["id"], Q["first_name"])
        self.assertEqual(r["receipt"].count("self-reported"), 2)
        self.assertIn(f"to {FUND}, self-reported", r["receipt"])

    async def test_a_title_that_has_the_day_isnt_dated_twice(self):
        rc = await self.game("Turf")
        on = dues.game_on(CHAT_ID, "Turf", rc)
        day = on.removeprefix("Turf on ")
        self.assertEqual(dues.game_on(CHAT_ID, f"Turf {day}", rc), f"Turf {day}")
        self.assertEqual(dues.game_on(CHAT_ID, "<Empty>", rc), f"Game of {day}")
