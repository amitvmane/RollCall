"""/dues is one message, and marking penalties one screen (owner, 2026-12-27:
"16 to 18 players … it's getting so screen heavy")."""
import db
from helpers import CHAT_ID, ADMIN_USER, USERS, make_call
from mock_helpers import get_mock_bot
from services import dues as dues_svc
from test_dues_flow_2026_12_15 import _Base, _WebBase, _enable_dues

A, B, C = USERS[:3]
MID = 4242


def _rows(kb):
    """The keyboard as rows, whatever shape the mock keeps."""
    return [r if isinstance(r, (list, tuple)) else [r] for r in kb.keyboard]


class _Hub(_Base):

    async def asyncSetUp(self):
        await super().asyncSetUp()
        _enable_dues()
        db.update_chat_settings(CHAT_ID, upi_vpa="group@okaxis", treasury_upi="fund@okaxis")
        from handlers import dues as h, dues_hub, payment_panel, penalty_panel
        self.h, self.hub, self.pay, self.pen = h, dues_hub, payment_panel, penalty_panel
        for d in (dues_hub._views, dues_hub._drafts, payment_panel._sessions, penalty_panel._sessions,
                  penalty_panel._posts, payment_panel._receipts, payment_panel._confirming, payment_panel._qr_sent,
                  h._pending_upi_input, self.bs._pending_subsidy_input):
            d.clear()

    async def tap(self, data, user=ADMIN_USER, mid=MID):
        """Tap through the handler the real bot would pick."""
        h = self.h
        table = (("dueshub:", self.hub.dues_hub_callback), ("pen_", self.pen.penalty_panel_callback),
                 ("pay_", self.pay.payment_panel_callback), ("duespay:", self.pay.member_button), ("setcol", h.settle_collector_callback),
                 ("settle_confirm:", h.settle_confirm_callback), ("settle_pick:", h.settle_pick_callback),
                 ("settle_fee:", h.settle_fee_callback), ("settle_custom:", h.settle_custom_callback),
                 ("settle_fund:", h.settle_fund_callback), ("settle_sub:", h.settle_fund_callback),
                 ("settle_cupi:", h.settle_collector_upi_callback), ("settle_pen:", h.settle_penalties_callback),
                 ("settle_empty:", h.settle_empty_callback), ("cgd_go:", h.cancel_game_dues_confirm_callback))
        fn = next(f for p, f in table if data.startswith(p))
        await fn(make_call(data, user, message_id=mid))

    def screen(self):
        """(text, {label: callback}) of the message as last drawn."""
        a, kw = get_mock_bot().edit_message_text.call_args
        kb = self.last_edited_markup()
        return a[0], {b.text: b.callback_data for r in _rows(kb) for b in r}

    def alert(self):
        a, kw = get_mock_bot().answer_callback_query.call_args
        return a[1] if len(a) > 1 else None

    def button(self, starts):
        return next(d for d in self.screen()[1].values() if d.startswith(starts))

    def quiet(self):
        get_mock_bot().send_message.reset_mock()


class TestOneMessage(_Hub):

    async def test_a_whole_settlement_happens_in_one_message(self):
        rc = await self._ended_game("Turf", "1200", USERS[:7])
        self.quiet()
        await self.tap("dueshub:home")
        self.assertIn("To settle: Turf", self.screen()[0])
        await self.tap("dueshub:settle")
        self.assertIn("7 played", self.screen()[0])
        await self.tap(self.button("pen_d:"))
        text, _ = self.screen()
        self.assertIn("₹1200 ÷ 7 players", text)
        await self.tap(f"setcol_l:{rc}")
        await self.tap(f"setcol:{rc}:{B['id']}")
        await self.tap(f"setcol_paid:{rc}")
        self.assertIn("Collector: User2 (paid the ground", self.screen()[0])
        self.assertEqual(self.sent_count(), 0, f"nothing posted before Settle: {self.sent_texts()}")
        await self.tap(self.button("settle_confirm:"))
        self.assertIn("is settled", self.screen()[0])
        posted = self.sent_texts()
        self.assertEqual(sum("Game closed" in t for t in posted), 1, posted)
        self.assertIn("Who still owes", posted[0])
        self.assertEqual(len(posted), 1, posted)            # sums and list in ONE post
        self.assertEqual(get_mock_bot().send_photo.call_count, 0)
        self.assertIsNotNone(db.get_game_closure(rc))

    async def test_every_screen_opens_in_the_same_message(self):
        rc = await self._ended_game("Old", "300", USERS[:3])
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        self.quiet()
        for data in ("home", "money", "ledger", "fund", "games", f"game:{rc}", f"undo:{rc}",
                     "settings", "pen", "remind", "owe", "upi:group", "setup"):
            await self.tap(f"dueshub:{data}")
            text, buttons = self.screen()
            self.assertTrue(text and buttons, data)
            self.assertTrue(any(d.startswith(("dueshub:", "cgd_go")) for d in buttons.values()), f"no way back: {data}")
        self.assertEqual(self.sent_count(), 0, self.sent_texts())

    async def test_undo_from_the_message(self):
        rc = await self._ended_game("Old", "300", USERS[:3])
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        await self.tap(f"dueshub:undo:{rc}")
        await self.tap(self.button("cgd_go:"))
        self.assertIsNone(db.get_game_closure(rc))
        self.assertEqual(self._balance(A["id"]), 0)
        self.assertIn("To settle: Old", self.screen()[0])

    async def test_a_message_that_was_deleted_is_sent_again(self):
        bot = get_mock_bot()
        self.quiet()
        bot.edit_message_text.side_effect = Exception("message to edit not found")
        try:
            await self.tap("dueshub:money")
        finally:
            bot.edit_message_text.side_effect = None
        self.assertTrue(any("Money" in t for t in self.sent_texts()))


class TestPenaltiesOnOneScreen(_Hub):

    async def test_eighteen_players_fit_one_short_screen(self):
        from handlers.penalty_panel import _PenaltySession, _player_view, _tier_view
        members = [{"user_id": i, "member_name": f"Player{i}", "_identity": i} for i in range(1, 19)]
        s = _PenaltySession(CHAT_ID, 1, "Turf", members, True)
        tiers = db.get_penalty_tiers(CHAT_ID)
        _, kb = _tier_view(s, tiers)
        self.assertEqual(len([b for r in _rows(kb) for b in r]), 4, "names only once you mark someone")
        rows = []
        from telebot.types import InlineKeyboardMarkup
        real = InlineKeyboardMarkup.row
        with __import__("unittest.mock").mock.patch.object(
                InlineKeyboardMarkup, "row", autospec=True,
                side_effect=lambda k, *b: rows.append(b) or real(k, *b)):
            _player_view(s, tiers[0], tiers)
        names = [r for r in rows if r[0].callback_data.startswith("pen_g:")]
        self.assertEqual([len(r) for r in names], [3] * 6)

    async def test_two_penalties_one_save_one_post(self):
        rc = await self._ended_game("Turf", "300", USERS[:3])
        await self.tap("dueshub:settle")
        s = self.pen._sessions[(CHAT_ID, MID)]
        at = {m["user_id"]: i for i, m in enumerate(s.members)}
        self.quiet()
        await self.tap(f"pen_e:{rc}")
        from utils.text import callback_key
        await self.tap(f"pen_t:{rc}:{callback_key('late_short')}")
        await self.tap(f"pen_g:{rc}:{at[A['id']]}")
        await self.tap(f"pen_t:{rc}:{callback_key('ditch')}")
        await self.tap(f"pen_g:{rc}:{at[B['id']]}")
        self.assertIn("💾 Save (2)", self.screen()[1])
        self.assertEqual(self._balance(A["id"]), 0, "nothing charged before Save")
        await self.tap(f"pen_a:{rc}")
        self.assertEqual((self._balance(A["id"]), self._balance(B["id"]), self._balance(C["id"])), (50, 200, 0))
        self.assertEqual(self.sent_count(), 1, self.sent_texts())
        post = self.sent_texts()[0]
        self.assertTrue("User1" in post and "User2" in post and "fund@okaxis" in post, post)
        self.assertIn("Next: cost ➡", self.screen()[1])
        # Moved from late to no-show: one penalty, not both.
        await self.tap(f"pen_t:{rc}:{callback_key('ditch')}")
        await self.tap(f"pen_g:{rc}:{at[A['id']]}")
        await self.tap(f"pen_a:{rc}")
        self.assertEqual((self._balance(A["id"]), db.get_fund_balance(CHAT_ID)), (200, 400))

    async def test_leaving_without_saving_charges_nobody(self):
        rc = await self._ended_game("Turf", "300", USERS[:3])
        await self.tap("dueshub:settle")
        await self.tap(f"pen_e:{rc}")
        await self.tap(f"pen_g:{rc}:0")
        await self.tap(f"pen_b:{rc}")
        await self.tap(f"pen_e:{rc}")
        self.assertIn("◀ Back", self.screen()[1])
        self.assertIn("💾 Save", self.screen()[1])
        self.assertEqual(sum(b["balance"] for b in db.get_all_dues_balances(CHAT_ID)), 0)

    async def test_buttons_work_after_a_restart(self):
        rc = await self._ended_game("Turf", "300", USERS[:3])
        await self.tap("dueshub:settle")
        self.pen._sessions.clear()
        await self.tap(f"pen_g:{rc}:1")
        self.assertIn("late or a no-show", self.screen()[0])
        self.assertIn((CHAT_ID, MID), self.pen._sessions)
        self.assertEqual(self._balance(B["id"]), 0)


class TestCheckCard(_Hub):

    async def card(self, fee="300", n=3):
        rc = await self._ended_game("Turf", fee, USERS[:n])
        await self.tap(f"setcol_b:{rc}")
        return rc

    async def test_where_each_part_goes(self):
        rc = await self.card()
        text, _ = self.screen()
        self.assertIn("🏟 Ground share → `group@okaxis`", text)
        self.assertIn("⚠️ Fines → Treasury Fund Balance · `fund@okaxis`", text)
        await self.tap(f"setcol:{rc}:{B['id']}")
        await self.tap(f"settle_cupi:{rc}")
        await self.h.dues_setup_upi_reply(self.msg("bob@okaxis", ADMIN_USER))
        text, _ = self.screen()
        self.assertIn("🏟 Ground share → User2 · `bob@okaxis`", text)
        self.assertIn("⚠️ Fines → Treasury Fund Balance · `fund@okaxis`", text)
        # …and that is what the members are told to pay.
        await self.tap(self.button("settle_confirm:"))
        self.assertEqual([p["upi"] for p in dues_svc.payees(CHAT_ID, A["id"])], ["bob@okaxis"])

    async def test_one_line_when_it_is_one_address(self):
        db.update_chat_settings(CHAT_ID, treasury_upi=None)
        await self.card()
        self.assertIn("💳 Ground share and fines → `group@okaxis`", self.screen()[0])

    async def test_changed_amounts_are_shown_again_not_charged(self):
        rc = await self.card()
        data = self.button("settle_confirm:")
        dues_svc.set_game_fee(CHAT_ID, rc, "600", 1, "Web")
        await self.tap(data)
        self.assertIsNone(db.get_game_closure(rc))
        self.assertIn("changed", self.alert())
        self.assertIn("₹200/head", self.screen()[0])
        await self.tap(self.button("settle_confirm:"))
        self.assertEqual(db.get_game_closure(rc)["per_head"], 200)

    async def test_a_second_tap_settles_once(self):
        rc = await self.card()
        data = self.button("settle_confirm:")
        await self.tap(data)
        self.quiet()
        await self.tap(data)
        self.assertEqual(self.sent_count(), 0, self.sent_texts())
        self.assertEqual(self._balance(A["id"]), 100)

    async def test_the_fund_pays_part(self):
        db.add_fund_transaction(CHAT_ID, None, "topup", 90, "seed", 1, "Admin")
        rc = await self.card()
        await self.tap(f"settle_fund:{rc}")
        self.assertIn("₹50", self.screen()[1])
        await self.tap(self.screen()[1]["₹50"])
        self.assertIn("−₹50", self.screen()[0])
        await self.tap(f"settle_custom:{rc}")
        await self.h.settle_subsidy_reply(self.msg("500", ADMIN_USER))       # more than the fund has
        self.assertIn("₹90", self.sent_texts()[-1])
        await self.h.settle_subsidy_reply(self.msg("60", ADMIN_USER))        # still being asked
        self.assertIn("−₹60", self.screen()[0])
        await self.tap(self.button("settle_confirm:"))
        self.assertEqual(db.get_game_closure(rc)["subsidy"], 60)
        self.assertFalse(self.hub._drafts)

    async def test_going_back_stops_waiting_for_a_number(self):
        rc = await self.card()
        await self.tap(f"settle_fee:{rc}")
        self.assertIn((CHAT_ID, ADMIN_USER["id"]), self.bs._pending_subsidy_input)
        await self.tap(f"setcol_b:{rc}")
        self.assertFalse(self.bs._pending_subsidy_input, "a later '5' in the chat would become the ground cost")

    async def test_a_changed_collector_does_not_get_the_last_ones_address(self):
        rc = await self.card()
        await self.tap(f"setcol:{rc}:{B['id']}")
        await self.tap(f"settle_cupi:{rc}")
        dues_svc.set_collector(CHAT_ID, "", None, 1, "Web", rollcall_id=rc, known_identity=C["id"])
        await self.h.dues_setup_upi_reply(self.msg("bob@okaxis", ADMIN_USER))
        row = db.get_rollcall(rc)
        self.assertEqual((row["collector_uid"], row["collector_upi"]), (C["id"], None))


class TestSettingsAndSync(_Hub):

    async def test_switches_and_addresses(self):
        self.quiet()
        await self.tap("dueshub:settings")
        for label, key in (("Sunday reminder", "weekly_nudge"), ("Sunday balances", "weekly_report"),
                           ("Take turns collecting", "collector_rotation")):
            await self.tap(self.screen()[1][f"◻ {label}"])
            self.assertTrue(dues_svc.get_dues_settings(CHAT_ID)[key], label)
            await self.tap(self.screen()[1][f"✅ {label}"])
            self.assertFalse(dues_svc.get_dues_settings(CHAT_ID)[key], label)
        await self.tap(self.screen()[1]["✅ Members mark themselves paid"])
        self.assertEqual(dues_svc.get_dues_settings(CHAT_ID)["dues_self_paid_mode"], "off")
        self.assertEqual(self.sent_count(), 0)
        await self.tap("dueshub:upi:fund")
        await self.h.dues_setup_upi_reply(self.msg("new@okaxis", ADMIN_USER))
        s = dues_svc.get_dues_settings(CHAT_ID)
        self.assertEqual((s["treasury_upi"], s["upi_vpa"]), ("new@okaxis", "group@okaxis"))
        self.assertTrue(any("new@okaxis" in t for t in self.sent_texts()), "where money goes is told to the group")

    async def test_reminder_asks_first(self):
        dues_svc.adjust_dues(CHAT_ID, "User1", 100, "old", 1, "Admin", known_identity=A["id"])
        self.quiet()
        await self.tap("dueshub:remind")
        self.assertEqual(self.sent_count(), 0)
        await self.tap("dueshub:remind_go")
        self.assertGreaterEqual(self.sent_count(), 1)

    async def test_the_message_follows_a_change_made_elsewhere(self):
        import live_sync
        live_sync._last_rev.clear()
        rc = await self._ended_game("Turf", "300", USERS[:3])
        await self.tap(f"setcol_b:{rc}")
        await live_sync.sync_chat(CHAT_ID)
        edits = get_mock_bot().edit_message_text
        edits.reset_mock()
        await live_sync.sync_chat(CHAT_ID)
        self.assertEqual(edits.call_count, 0, "nothing changed, nothing redrawn")
        dues_svc.set_game_fee(CHAT_ID, rc, "900", 1, "Web")
        await live_sync.sync_chat(CHAT_ID)
        self.assertIn("₹300/head", self.screen()[0])
        await dues_svc.close_game(CHAT_ID, 0, 1, "Web", target_rollcall_id=rc)
        await live_sync.sync_chat(CHAT_ID)
        self.assertIn("is settled", self.screen()[0])

    async def test_a_question_is_not_redrawn_while_it_waits(self):
        import live_sync
        rc = await self._ended_game("Turf", "300", USERS[:3])
        await self.tap(f"settle_fee:{rc}")
        get_mock_bot().edit_message_text.reset_mock()
        dues_svc.set_game_fee(CHAT_ID, rc, "900", 1, "Web")
        live_sync._last_rev.clear()
        await live_sync.sync_chat(CHAT_ID)
        self.assertFalse([a for a, _ in get_mock_bot().edit_message_text.call_args_list if a[2] == MID])

    async def test_members_and_made_up_ids_are_refused(self):
        rc = await self._ended_game("Turf", "300", USERS[:3])
        db.get_or_create_chat(-100_555)
        db.update_chat_settings(-100_555, dues_enabled=1)
        get_mock_bot().edit_message_text.reset_mock()
        await self.hub.dues_hub_callback(make_call(f"dueshub:game:{rc}", ADMIN_USER, chat_id=-100_555, message_id=1))
        await self.h.settle_fund_callback(make_call(f"settle_sub:{rc}:50p", ADMIN_USER, chat_id=-100_555, message_id=1))
        await self.h.settle_collector_upi_callback(make_call(f"settle_cupi:{rc}", ADMIN_USER, chat_id=-100_555,
                                                             message_id=1))
        self.assertFalse(self.hub._drafts)
        self.assertFalse(any("Turf" in t for t in self.edited_texts()))
        self.mgr.set_admin_rights(CHAT_ID, True)
        get_mock_bot().get_chat_member.return_value.status = "member"
        try:
            for data in ("dueshub:set:self:0", f"settle_sub:{rc}:50p", f"settle_cupi:{rc}"):
                await self.tap(data, user=USERS[5])
        finally:
            get_mock_bot().get_chat_member.return_value.status = "administrator"
            self.mgr.set_admin_rights(CHAT_ID, False)
        self.assertEqual(dues_svc.get_dues_settings(CHAT_ID)["dues_self_paid_mode"], "auto")
        self.assertFalse(self.hub._drafts)


class TestWebSavesTheSameWay(_WebBase):

    def setUp(self):
        super().setUp()
        _enable_dues()
        db.update_chat_settings(CHAT_ID, upi_vpa="group@okaxis", treasury_upi="fund@okaxis")

    def pen(self, rc, *people):
        return self.post(f"/game/{rc}/penalties", {"people": [
            {("user_id" if isinstance(w, int) else "proxy_name"): w, "tier_name": t} for w, t in people]})

    async def test_several_people_one_post(self):
        rc = await self._ended_game("Turf", "300", USERS[:3])
        get_mock_bot().send_message.reset_mock()
        r = self.pen(rc, (A["id"], "late_short"), (B["id"], "ditch"))
        self.assertEqual((r.status_code, r.json()["charged"]), (200, 2), r.text)
        self.assertEqual((self._balance(A["id"]), self._balance(B["id"])), (50, 200))
        posts = [t for t in self.sent_texts() if "Penalties" in t]
        self.assertEqual(len(posts), 1, posts)
        self.assertIn("fund@okaxis", posts[0])
        # The same again changes nothing and says nothing.
        self.assertEqual(self.pen(rc, (A["id"], "late_short")).json()["charged"], 0)
        self.assertEqual(self._balance(A["id"]), 50)
        # Swapped and taken off.
        r = self.pen(rc, (A["id"], "ditch"), (B["id"], None))
        self.assertEqual((r.json()["charged"], r.json()["removed"]), (1, 2), r.text)
        self.assertEqual((self._balance(A["id"]), self._balance(B["id"])), (200, 0))
        self.assertEqual(db.get_fund_balance(CHAT_ID), 200)

    async def test_refused(self):
        rc = await self._ended_game("Turf", "300", USERS[:3])
        self.assertEqual(self.pen(rc, (999999, "ditch")).status_code, 404)
        self.assertEqual(self.pen(rc, (A["id"], "nope")).status_code, 422)
        member = get_mock_bot().get_chat_member.return_value
        was, member.status = member.status, "member"
        try:
            r = self.post(f"/game/{rc}/penalties", {"people": [{"user_id": A["id"], "tier_name": "ditch"}]}, uid=B["id"])
        finally:
            member.status = was
        self.assertEqual(r.status_code, 403, r.text)
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        self.assertGreaterEqual(self.pen(rc, (A["id"], "ditch")).status_code, 400)
        self.assertEqual(self._balance(A["id"]), 100)

    async def test_the_collectors_address(self):
        rc = await self._ended_game("Turf", "300", USERS[:3])

        def pick(uid, **kw):
            return self.post(f"/game/{rc}/collector", {"user_id": uid, "paid_ground": False, **kw})
        self.assertEqual(pick(B["id"], upi="bob@okaxis").status_code, 200)
        self.assertEqual(self.get(f"/game/{rc}").json()["pay_to"],
                         {"game": "bob@okaxis", "fund": "fund@okaxis", "own": True})
        pick(B["id"])                                    # only the paid tick changed: kept
        self.assertEqual(self.get(f"/game/{rc}").json()["collector_upi"], "bob@okaxis")
        self.assertEqual(pick(B["id"], upi="not an address").status_code, 422)
        pick(B["id"], upi="")
        self.assertEqual(self.get(f"/game/{rc}").json()["pay_to"]["game"], "group@okaxis")
        pick(B["id"], upi="bob@okaxis")
        pick(C["id"])                                    # someone else: never Bob's address
        self.assertIsNone(self.get(f"/game/{rc}").json()["collector_upi"])


class TestButtonsStayPut(_Hub):
    """Owner, 2026-12-27: tapping an option moved every other button."""

    @staticmethod
    def shape(kb):
        return [len(r) for r in _rows(kb)]

    async def test_marking_penalties_keeps_the_same_rows(self):
        rc = await self._ended_game("Turf", "1200", USERS[:5])
        await self.tap("dueshub:settle")
        await self.tap(f"pen_e:{rc}")
        text, first = self.screen()[0], self.shape(self.last_edited_markup())
        tiers = [d for d in self.screen()[1].values() if d.startswith("pen_t:")]
        for tier in tiers:
            await self.tap(tier)
            self.assertEqual(self.screen()[0].count("\n"), text.count("\n"))
            self.assertEqual(self.shape(self.last_edited_markup()), first)
            for i in (0, 1, 0):
                await self.tap(f"pen_g:{rc}:{i}")
                _t, kb = self.pen._player_view(self.pen._sessions[(CHAT_ID, MID)], db.get_penalty_tiers(CHAT_ID)[0],
                                               db.get_penalty_tiers(CHAT_ID))
                self.assertEqual(self.shape(kb), first)

    async def test_a_payment_does_not_rearrange_the_list(self):
        for u, name in ((A, "A Very Long Player Name"), (B, "Bo"), (C, "Cy")):
            db.add_dues_entry(CHAT_ID, None, u["id"], name, "adjustment", 100, "x", 1, "Admin")
        await self.tap("dueshub:owe")
        self.assertEqual(self.shape(self.last_edited_markup())[:3], [1, 1, 1])
        dues_svc.mark_paid(CHAT_ID, "x", 1, "Admin", is_admin=True, known_identity=A["id"])
        await self.pay.sync_panels(CHAT_ID)
        self.assertEqual(self.shape(self.last_edited_markup())[:2], [1, 1])
