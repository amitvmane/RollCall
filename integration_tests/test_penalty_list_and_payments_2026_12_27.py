"""Penalty list you can edit, IN players only, and one quiet Payments message
(owner, 2026-12-27)."""
import db
from helpers import CHAT_ID, ADMIN_USER, USERS, make_call
from mock_helpers import get_mock_bot
from services import dues as dues_svc, ghost as ghost_svc, late_arrivals as late_svc
from test_dues_flow_2026_12_15 import _Base, _WebBase, _datas, _enable_dues

A, B, C, D = USERS[:4]


class _Panel(_Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        _enable_dues()
        from handlers import penalty_panel as pp, payment_panel
        self.pp = pp
        pp._sessions.clear()
        payment_panel._receipts.clear()
        payment_panel._receipt_locks.clear()

    async def game(self, ins=(A, B), outs=(C,), guests=()):
        rc = await self.start_rc("Game")
        rc.event_fee = "400"
        rc.save()
        for u in list(ins) + list(outs):
            await self.vote_in(u)
        for u in outs:
            await self.vote_out(u)
        rc_id = rc.id
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        self.pp._sessions.clear()
        await self.pp.send_penalty_panel(CHAT_ID, rc_id, "Game", ghost_eligible=True)
        (self.key, self.s), = self.pp._sessions.items()
        return rc_id

    async def tap(self, data):
        await self.pp.penalty_panel_callback(make_call(data, ADMIN_USER, message_id=self.key[1]))

    def key_for(self, tier):
        from utils.text import callback_key
        return callback_key(tier)

    async def tick(self, rc, tier, *idx):
        await self.tap(f"pen_t:{rc}:{self.key_for(tier)}")
        for i in idx:
            await self.tap(f"pen_g:{rc}:{i}")
        await self.tap(f"pen_a:{rc}")


class TestPenaltyList(_Panel):

    async def test_only_in_players_and_someone_added(self):
        rc = await self.game()
        self.assertEqual({m["user_id"] for m in self.s.members}, {A["id"], B["id"]})
        await self.tap(f"pen_t:{rc}:{self.key_for('late_short')}")
        _, kb = self.pp._pick_view(self.s, 0)
        people = [d for d in _datas(kb) if d.startswith("pen_p:")]
        self.assertEqual(people[0], f"pen_p:{rc}:u{C['id']}:p")          # who dropped out comes first
        await self.tap(f"pen_p:{rc}:u{C['id']}:o")                       # penalty only
        await self.tap(f"pen_a:{rc}")
        self.assertEqual(self._balance(C["id"]), 50)
        # Never arrived, so charged but not a late arrival.
        self.assertEqual(late_svc.late_keys(rc), set())

    async def test_untick_takes_the_charge_and_the_late_mark_off(self):
        rc = await self.game()
        i = next(i for i, m in enumerate(self.s.members) if m["user_id"] == A["id"])
        await self.tick(rc, "late_short", i)
        self.assertEqual((self._balance(A["id"]), db.get_fund_balance(CHAT_ID)), (50, 50))
        self.assertEqual(late_svc.late_keys(rc), {f"u{A['id']}"})
        await self.tick(rc, "late_short", i)
        self.assertEqual((self._balance(A["id"]), db.get_fund_balance(CHAT_ID)), (0, 0))
        self.assertEqual(late_svc.late_keys(rc), set())
        self.assertEqual(len([e for e in db.get_dues_entries_for_rollcall(rc)]), 2)   # nothing deleted
        # …and the right tier can be charged instead.
        await self.tick(rc, "late_long", i)
        self.assertEqual(self._balance(A["id"]), 100)

    async def test_untick_no_show_undoes_the_no_show(self):
        rc = await self.game()
        i = next(i for i, m in enumerate(self.s.members) if m["user_id"] == A["id"])
        await self.tick(rc, "ditch", i)
        self.assertEqual(ghost_svc.recorded(rc), {A["id"]})
        self.assertEqual(db.get_ghost_count(CHAT_ID, A["id"]), 1)
        await self.tick(rc, "ditch", i)
        self.assertEqual(ghost_svc.recorded(rc), set())
        self.assertEqual(db.get_ghost_count(CHAT_ID, A["id"]), 0)
        self.assertEqual(self._balance(A["id"]), 0)

    async def test_added_person_who_never_voted_is_charged_not_a_no_show(self):
        db.upsert_chat_member(CHAT_ID, D["id"], D["first_name"], D.get("username"))
        rc = await self.game()
        await self.tap(f"pen_t:{rc}:{self.key_for('ditch')}")
        await self.tap(f"pen_p:{rc}:u{D['id']}")
        await self.tap(f"pen_a:{rc}")
        self.assertEqual(self._balance(D["id"]), 200)
        self.assertEqual(ghost_svc.recorded(rc), set())

    async def test_charged_elsewhere_meanwhile_is_not_taken_off(self):
        rc = await self.game()
        i = next(i for i, m in enumerate(self.s.members) if m["user_id"] == A["id"])
        await self.tap(f"pen_t:{rc}:{self.key_for('late_short')}")
        await self.tap(f"pen_g:{rc}:{i}")
        dues_svc.charge_tier(CHAT_ID, rc, "late_short", [{"member_name": "A", "_identity": A["id"]}], 1, "Web")
        await self.tap(f"pen_a:{rc}")
        self.assertEqual(self._balance(A["id"]), 50)

    async def test_settle_card_reopens_the_list(self):
        rc = await self.game()
        i = next(i for i, m in enumerate(self.s.members) if m["user_id"] == A["id"])
        await self.tick(rc, "late_short", i)
        await self.tap(f"pen_d:{rc}")
        self.assertFalse(self.pp._sessions)
        from handlers.dues import settle_penalties_callback
        await settle_penalties_callback(make_call(f"settle_pen:{rc}", ADMIN_USER, message_id=self.key[1]))
        self.s = self.pp._sessions[self.key]
        self.assertEqual(self.s.applied, {"late_short": 1})
        await self.tick(rc, "late_short", i)
        self.assertEqual(self._balance(A["id"]), 0)


class TestPayments(_Panel):

    async def test_one_quiet_message_for_all_payments(self):
        from unittest.mock import AsyncMock
        bot = get_mock_bot()
        for u in (A, B, C):
            dues_svc.adjust_dues(CHAT_ID, u["first_name"], 100, "old", 1, "Admin", known_identity=u["id"])
        from handlers import payment_panel as pay, dues as h
        bot.set_message_reaction = AsyncMock()
        bot.send_message.reset_mock()
        bot.edit_message_text.reset_mock()
        for u in (A, B, C):
            await pay.post_payment(CHAT_ID, dues_svc.mark_paid(
                CHAT_ID, u["first_name"], 1, "Amit", is_admin=True, known_identity=u["id"]))
        self.assertEqual(bot.send_message.call_count, 1)
        self.assertTrue(bot.send_message.call_args.kwargs["disable_notification"])
        text = bot.edit_message_text.call_args.args[0]
        self.assertIn("3, ₹300 in all", text)
        for u in (A, B, C):
            self.assertIn(u["first_name"], text)
        # A typed /paid joins it, and is acknowledged on the command itself.
        dues_svc.adjust_dues(CHAT_ID, A["first_name"], 100, "old", 1, "Admin", known_identity=A["id"])
        await h.mark_paid(self.msg(f"/paid {A['first_name']} 100", ADMIN_USER))
        self.assertEqual(bot.send_message.call_count, 1)
        bot.set_message_reaction.assert_awaited_once()

    async def test_a_deleted_message_never_loses_a_payment(self):
        from handlers import payment_panel as pay
        bot = get_mock_bot()
        bot.send_message.reset_mock()
        await pay.post_payment(CHAT_ID, {"announcement": "x", "receipt": "✅ One", "amount": 1})
        bot.edit_message_text.side_effect = Exception("message to edit not found")
        try:
            await pay.post_payment(CHAT_ID, {"announcement": "x", "receipt": "✅ Two", "amount": 1})
        finally:
            bot.edit_message_text.side_effect = None
        self.assertIn("✅ Two", bot.send_message.call_args.args[1])


class TestWeb(_WebBase):

    async def test_charge_add_and_remove(self):
        rc = await self._ended_game("Game", "400", [A, B])
        db.upsert_chat_member(CHAT_ID, D["id"], D["first_name"], D.get("username"))
        g = self.get(f"/game/{rc}").json()
        self.assertIn(D["id"], [o["user_id"] for o in g["others"]])
        for u in (A, D):
            r = self.post(f"/game/{rc}/penalty", {"tier_name": "late_short", "user_id": u["id"]})
            self.assertEqual(r.status_code, 200, r.text)
        # The same one twice is refused.
        self.assertEqual(self.post(f"/game/{rc}/penalty", {"tier_name": "late_short", "user_id": A["id"]}).status_code, 422)
        g = self.get(f"/game/{rc}").json()
        self.assertEqual({p["user_id"] for p in g["penalties"]}, {A["id"], D["id"]})
        r = self.post(f"/game/{rc}/penalty/remove", {"tier_name": "late_short", "user_id": A["id"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((self._balance(A["id"]), self._balance(D["id"]), db.get_fund_balance(CHAT_ID)), (0, 50, 50))
        self.assertEqual(self.post(f"/game/{rc}/penalty/remove",
                                   {"tier_name": "late_short", "user_id": A["id"]}).status_code, 422)
        self.assertEqual(self.post(f"/game/{rc}/penalty",
                                   {"tier_name": "late_short", "user_id": 999999}).status_code, 404)
        # Admins only: an ordinary member is refused.
        member = get_mock_bot().get_chat_member.return_value
        was, member.status = member.status, "member"
        try:
            r = self.post(f"/game/{rc}/penalty/remove",
                          {"tier_name": "late_short", "user_id": D["id"]}, uid=B["id"])
        finally:
            member.status = was
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(self._balance(D["id"]), 50)
