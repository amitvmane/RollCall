"""The owner's list of 30 Dec: someone who played without a fine, fees and
penalties told apart, past dues game by game with each game's own address,
dues in a private chat with the bot, and the same on the web."""
import os
from unittest.mock import AsyncMock, patch

import data_audit
import db
from exceptions import insufficientPermissions, staleAmount
from helpers import ADMIN_USER, CHAT_ID, USERS, make_call
from mock_helpers import get_mock_bot
from services import dues as dues_svc
from services import late_arrivals as late_svc
from services import my_dues as mine
from test_dues_one_message_2026_12_27 import MID
from test_dues_someone_else_played_2026_12_29 import _Players
from utils.text import callback_key

A, B, C, D = USERS[:4]


class _Base(_Players):

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from handlers import my_dues as md
        self.md = md
        get_mock_bot().send_photo = AsyncMock()      # its own, so no other test counts these
        self.addCleanup(setattr, get_mock_bot(), "send_photo", AsyncMock())
        for u in (A, B, C):
            db.upsert_chat_member(CHAT_ID, u["id"], u["first_name"], u.get("username"))
            db.set_system_config(f"{md._KNOWN}{u['id']}", "")

    async def settle(self, title, cost, players, fined=(), subsidy=0, upi=None):
        rc = await self._ended_game(title, cost, players)
        if upi:
            dues_svc.set_collector(CHAT_ID, "", None, 1, "Admin", collector_upi=upi, rollcall_id=rc,
                                   known_identity=players[0]["id"])
        if fined:
            dues_svc.save_penalties(CHAT_ID, rc, [({"_identity": u["id"], "member_name": u["first_name"]}, "late_short")
                                                  for u in fined], 1, "Admin")
        res = await dues_svc.close_game(CHAT_ID, subsidy, 1, "Admin", target_rollcall_id=rc)
        await self.h._finish_settle_dues(CHAT_ID, res)
        return rc

    def post(self, rc):
        return next(m for (c, m), s in self.pay._sessions.items() if s.game == rc)

    async def dm(self, data, user=B):
        call = make_call(f"mydues:{data}", user, message_id=900)
        call.message.chat.id, call.message.chat.type = user["id"], "private"
        await self.md.my_dues_callback(call)

    def audit(self):
        self.assertEqual(data_audit.check_money(CHAT_ID), [])


class TestPlayedWithoutAFine(_Base):

    async def _open(self, tier):
        rc = await self._ended_game("Turf", "600", [A, B])
        await self.tap("dueshub:settle")
        await self.tap(f"pen_t:{rc}:{callback_key(tier)}")
        await self.tap(f"pen_m:{rc}:0")
        return rc

    async def test_the_default_shares_the_cost_only(self):
        await self._no_fine("late_short")

    async def test_also_when_the_no_show_penalty_was_picked(self):
        await self._no_fine("ditch")

    async def _no_fine(self, tier):
        rc = await self._open(tier)
        self.assertIn("No penalty", self.screen()[0])
        await self.tap(f"pen_p:{rc}:u{D['id']}:f")
        self.assertIn(D["first_name"], self.names(rc))
        self.assertIn("no penalty", self.alert())
        self.assertFalse(any("Save (" in t for t in self.screen()[1]))       # nothing is waiting to be charged
        await self.tap(f"pen_b:{rc}")
        self.assertEqual(self._balance(D["id"]), 0)
        p = dues_svc.game_preview(CHAT_ID, rc)
        self.assertEqual((p["in_count"], p["per_head"], p["penalties"]), (3, 200, []))
        self.assertEqual(late_svc.late_keys(rc), set())
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        self.assertEqual(self._balance(D["id"]), 200)
        self.audit()

    async def test_added_then_fined_and_not_fined_are_kept_apart(self):
        rc = await self._open("late_short")
        await self.tap(f"pen_p:{rc}:u{D['id']}:f")
        await self.tap(f"pen_m:{rc}:0:p")
        await self.tap(f"pen_p:{rc}:u{C['id']}:p")
        await self.tap(f"pen_a:{rc}")
        self.assertEqual((self._balance(D["id"]), self._balance(C["id"])), (0, 50))
        self.assertEqual(dues_svc.game_preview(CHAT_ID, rc)["in_count"], 4)

    async def test_a_no_show_never_counts_as_a_player(self):
        rc = await self._open("ditch")
        self.assertFalse(any("Played + fine" in t for t in self.screen()[1]))
        await self.tap(f"pen_p:{rc}:u{D['id']}:p")       # an old button
        self.assertNotIn(D["first_name"], self.names(rc))


class TestWhoOwes(_Base):

    async def test_fees_fund_and_penalties_are_told_apart(self):
        db.add_fund_transaction(CHAT_ID, None, "topup", 90, "seed", 1, "Admin")
        rc = await self.settle("HiAm", "100", [A, B, C], fined=[A], subsidy=10)
        session = self.pay._sessions[(CHAT_ID, self.post(rc))]
        text, _ = self.pay._list_now(session)
        self.assertIn("Who still owes* — 3 people, for this game\n"
                      "🏟 Game fees: ₹100 − ₹10 from Treasury Fund Balance = ₹90\n⚠️ Penalties: ₹50\n🧾 Total: *₹140*", text)
        dues_svc.mark_paid(CHAT_ID, "", 1, "Admin", is_admin=True, known_identity=B["id"])
        text, _ = self.pay._list_now(session)
        self.assertIn("— 2 people, for this game\n🏟 Game fees: ₹60\n", text)      # what is left, no stale sum
        for u in (A, C):
            dues_svc.mark_paid(CHAT_ID, "", 1, "Admin", is_admin=True, known_identity=u["id"])
        self.assertIn("everyone has paid", self.pay._list_now(session)[0])


class TestPastGames(_Base):

    async def three(self):
        """One: A's address. Two: the group's, which then changes. Three: the new one."""
        one = await self.settle("One", "300", [A, B, C], upi="amit@okaxis")
        two = await self.settle("Two", "600", [B, C], fined=[B])
        dues_svc.set_upi(CHAT_ID, "new@okaxis", 1, "Admin")
        three = await self.settle("Three", "200", [A, B])
        return one, two, three, self.post(three)

    async def test_the_whole_loop(self):
        one, two, three, mid = await self.three()
        await self.tap(f"pay_past:{three}", user=C, mid=mid)
        text, buttons = self.screen()
        self.assertEqual([d for d in buttons.values() if d.startswith("pay_game:")],
                         [f"pay_game:{three}:{two}", f"pay_game:{three}:{one}"])
        self.assertTrue(any(t.startswith("₹650 · Two on ") for t in buttons), buttons)
        await self.tap(f"pay_game:{three}:{two}", user=C, mid=mid)
        text, buttons = self.screen()
        self.assertRegex(text, r"Game closed: \*Two on \d+ \w+\*")
        self.assertIn("🏟 Game fees: ₹600\n⚠️ Penalties: ₹50\n🧾 Total: *₹650*", text)
        self.assertIn("group@okaxis", text)
        self.assertNotIn("new@okaxis", text)
        await self.tap(f"duespay:mine:{two}", user=C, mid=mid)
        self.assertIn("₹300 for this game", self.alert())
        await self.tap(self.button("pay_past:"), user=C, mid=mid)
        self.assertIn("Past dues*", self.screen()[0])
        await self.tap(f"pay_game:{three}:{one}", user=C, mid=mid)
        self.assertIn("amit@okaxis", self.screen()[0])
        await self.tap(self.button("pay_now:"), user=C, mid=mid)
        self.assertIn("Game closed: *Three on ", self.screen()[0])
        self.assertIn("new@okaxis", self.screen()[0])

    async def test_each_game_has_its_own_qr(self):
        one, two, three, mid = await self.three()
        for rc, upi in ((one, "amit@okaxis"), (two, "group@okaxis"), (three, "new@okaxis")):
            get_mock_bot().send_photo.reset_mock()
            await self.tap(f"duespay:qr:{rc}", user=B, mid=mid)
            said = get_mock_bot().send_photo.call_args.kwargs["caption"]
            self.assertIn(upi, said)
            self.assertIn({one: "One on ", two: "Two on ", three: "Three on "}[rc], said)
        await self.tap(f"duespay:qr:{one}", user=B, mid=mid)
        self.assertIn("already posted", self.alert())
        dues_svc.set_collector(CHAT_ID, "", None, 1, "Admin", collector_upi="fixed@okaxis", rollcall_id=one,
                               known_identity=A["id"])
        await self.tap(f"duespay:qr:{one}", user=B, mid=mid)     # its address was put right
        self.assertIn("fixed@okaxis", get_mock_bot().send_photo.call_args.kwargs["caption"])
        for k in self.pay._qr_sent:
            self.pay._qr_sent[k] -= 4000
        get_mock_bot().send_photo.reset_mock()
        await self.tap(f"duespay:qr:{two}", user=B, mid=mid)     # scrolled away since
        get_mock_bot().send_photo.assert_called_once()
        self.assertEqual({p["upi"] for p in dues_svc.payees(CHAT_ID, B["id"])},
                         {"fixed@okaxis", "group@okaxis", "new@okaxis", "fund@okaxis"})
        self.audit()

    async def test_moving_settled_games_to_the_new_address(self):
        one, two, three, mid = await self.three()
        said = dues_svc.set_upi(CHAT_ID, "last@okaxis", 1, "Admin", settled_too=True)["announcement"]
        self.assertIn("Settled games use it too", said)
        self.assertEqual([dues_svc.game_addresses(CHAT_ID, db.get_game_closure(rc))["game"] for rc in (one, two, three)],
                         ["amit@okaxis", "last@okaxis", "last@okaxis"])
        self.assertIn("/set_upi next@okaxis all", dues_svc.set_upi(CHAT_ID, "next@okaxis", 1, "Admin")["announcement"])

    async def test_marking_someone_in_a_past_game_pays_that_game_only(self):
        one, two, three, mid = await self.three()
        await self.tap(f"pay_game:{three}:{two}", mid=mid)
        i = next(i for i, r in enumerate(self.pay._sessions[(CHAT_ID, mid)].balances) if r["user_id"] == B["id"])
        await self.tap(f"pay_pick:{i}:u{B['id']}", mid=mid)
        self.assertIn("owes ₹350 for this game", self.screen()[0])
        await self.tap(self.button("pay_full:"), mid=mid)
        self.assertEqual({g["rollcall_id"]: g["amount"] for g in mine.games(CHAT_ID, B["id"])}, {one: 100, three: 100})
        self.assertIn("Game closed: *Two on ", self.screen()[0])       # still in that game
        self.audit()

    async def test_other_dues_and_wrong_games(self):
        dues_svc.adjust_dues(CHAT_ID, C["first_name"], 75, "old", 1, "Admin", known_identity=C["id"])
        rc = await self.settle("New", "200", [A, B])
        mid = self.post(rc)
        await self.tap(f"pay_past:{rc}", mid=mid)
        await self.tap(f"pay_game:{rc}:0", mid=mid)
        self.assertIn("Other dues", self.screen()[0])
        self.assertIn("Total: *₹75*", self.screen()[0])
        await self.tap(self.button("pay_pick:"), mid=mid)
        await self.tap(self.button("pay_full:"), mid=mid)
        self.assertEqual(self._balance(C["id"]), 0)
        await self.tap(f"pay_game:{rc}:99999999", mid=mid)
        self.assertIn("isn't in this group", self.alert())
        self.audit()

    async def test_it_goes_back_by_itself_and_a_new_game_takes_over(self):
        import live_sync
        one, two, three, mid = await self.three()
        await self.tap(f"pay_game:{three}:{two}", mid=mid)
        self.pay._sessions[(CHAT_ID, mid)].past_at -= 600
        await live_sync.sync_chat(CHAT_ID)
        self.assertIsNone(self.pay._sessions[(CHAT_ID, mid)].old)
        await self.tap(f"pay_game:{three}:{two}", mid=mid)
        await self.settle("Four", "200", [A, B])
        self.assertIn("Game closed: *Three on ", self.screen()[0])     # its own sums stay on the old post


class TestPrivateChat(_Base):

    def mine_now(self):
        """The private message as last drawn (the group's post is redrawn too)."""
        return [c.args[0] for c in get_mock_bot().edit_message_text.call_args_list
                if B["id"] in (c.args[1:2] + (c.kwargs.get("chat_id"),))][-1]

    async def _open(self, user=B, text="/my_dues"):
        self.quiet()
        m = self.msg(text, user)
        m.chat.id, m.chat.type = user["id"], "private"
        await (self.md.start_dues if text.startswith("/start") else self.h.my_dues)(m)
        a, kw = get_mock_bot().send_message.call_args
        return a[0], a[1]

    async def test_open_game_qr_and_pay(self):
        one = await self.settle("One", "300", [A, B, C], upi="amit@okaxis")
        two = await self.settle("Two", "600", [B, C], fined=[B])
        for text in ("/my_dues", "/start dues"):
            to, said = await self._open(text=text)
            self.assertEqual(to, B["id"])
            self.assertIn("You owe *₹450*\n🏟 Game fees: ₹400\n⚠️ Penalties: ₹50", said)
        await self.dm(f"r:{CHAT_ID}:{one}")
        self.assertIn("amit@okaxis", self.screen()[0])
        self.assertNotIn("group@okaxis", self.screen()[0])
        get_mock_bot().send_photo.reset_mock()
        await self.dm(f"q:{CHAT_ID}:{one}:0")
        self.assertEqual(get_mock_bot().send_photo.call_args.args[0], B["id"])
        self.assertRegex(get_mock_bot().send_photo.call_args.kwargs["caption"], r"One on \d+ \w+\n💳 ₹100 to .*\n`amit@okaxis`")
        await self.dm(f"p:{CHAT_ID}:{one}")
        self.assertEqual(self._balance(B["id"]), 450)           # asking records nothing
        yes = next(d for d in self.screen()[1].values() if d.startswith("mydues:y:"))
        self.assertLessEqual(len(yes.encode()), 64)
        self.quiet()
        await self.dm(yes[7:])
        self.assertEqual({g["rollcall_id"]: g["amount"] for g in mine.games(CHAT_ID, B["id"])}, {two: 350})
        sent = get_mock_bot().send_message.call_args_list
        self.assertEqual([c.args[0] for c in sent], [CHAT_ID])      # the group is told, once
        self.assertIn(B["first_name"], sent[0].args[1])
        self.assertIn("posted in the group", self.mine_now())
        await self.dm(yes[7:])                                   # a second tap
        self.assertIn("Not recorded", self.alert())
        self.assertEqual(self._balance(B["id"]), 350)
        self.audit()

    async def test_told_when_someone_else_records_it(self):
        await self.settle("One", "300", [A, B, C])

        async def pay(u, amount):
            self.quiet()
            await self.pay.post_payment(CHAT_ID, dues_svc.mark_paid(
                CHAT_ID, "", 1, "Amit", amount=amount, is_admin=True, known_identity=u["id"]))
            return [c.args for c in get_mock_bot().send_message.call_args_list if c.args[0] == u["id"]]
        self.assertEqual(await pay(B, 10), [])                   # never opened it: never written to
        await self._open(B)
        told = await pay(B, 40)
        self.assertEqual(len(told), 1)
        self.assertIn("₹40 is recorded", told[0][1])
        self.assertIn("noted by Amit", told[0][1])
        self.assertIn("you owe ₹50", told[0][1])
        real = get_mock_bot().send_message.side_effect

        async def blocked(cid, *a, **k):
            raise Exception("Forbidden: bot was blocked by the user")
        get_mock_bot().send_message.side_effect = blocked
        try:
            await self.md.tell_payer(CHAT_ID, {"user_id": B["id"], "amount": 5})
        finally:
            get_mock_bot().send_message.side_effect = real
        self.assertEqual(await pay(B, 10), [])                   # blocked: not tried again
        self.assertEqual(self._balance(B["id"]), 40)

    async def test_only_their_own_and_only_in_private(self):
        rc = await self.settle("One", "300", [A, B, C])
        call = make_call(f"mydues:g:{CHAT_ID}", B, message_id=MID)
        call.message.chat.type = "supergroup"
        await self.md.my_dues_callback(call)
        self.assertIn("private chat", self.alert())
        stranger = {"id": 777001, "first_name": "Eve", "username": "eve"}
        for data in (f"g:{CHAT_ID}", f"r:{CHAT_ID}:{rc}", f"p:{CHAT_ID}:{rc}", f"y:{CHAT_ID}:{rc}:100p", f"l:{CHAT_ID}"):
            await self.dm(data, stranger)
            self.assertIn("no longer in that group", self.alert())
            self.assertNotIn("₹", self.screen()[0])
        for bad in (f"r:{CHAT_ID}:abc", f"r:{CHAT_ID}:99999", f"q:{CHAT_ID}:{rc}:9", f"g:{CHAT_ID}", "h", f"l:{CHAT_ID}"):
            await self.dm(bad)

    async def test_members_may_not_record_themselves(self):
        rc = await self.settle("One", "300", [A, B, C])
        db.update_chat_settings(CHAT_ID, dues_self_paid_mode="off")
        await self.dm(f"r:{CHAT_ID}:{rc}")
        self.assertFalse(any(d.startswith("mydues:p") for d in self.screen()[1].values()))
        await self.dm(f"y:{CHAT_ID}:{rc}:{self.h._btn_amount(CHAT_ID, 100)}")
        self.assertEqual(self._balance(B["id"]), 100)
        with self.assertRaises(insufficientPermissions):
            mine.record(CHAT_ID, B["id"], "B", "x", rc)

    async def test_everything_at_once_credit_and_nothing(self):
        await self.settle("One", "300", [A, B, C])
        await self.settle("Two", "600", [B, C], fined=[B])
        await self.dm(f"p:{CHAT_ID}:a")
        await self.dm(next(d for d in self.screen()[1].values() if d.startswith("mydues:y:"))[7:])
        self.assertEqual(self._balance(B["id"]), 0)
        self.assertIn("All settled", self.mine_now())
        dues_svc.adjust_dues(CHAT_ID, B["first_name"], -30, "gave ahead", 1, "Admin", known_identity=B["id"])
        await self.dm(f"g:{CHAT_ID}")
        self.assertIn("₹30 in credit", self.screen()[0])
        _, said = await self._open({"id": 777002, "first_name": "New", "username": None})
        self.assertIn("None of your groups", said)
        self.audit()


class TestSharedRules(_Base):

    async def test_the_same_refusals_everywhere(self):
        one = await self.settle("One", "300", [A, B, C])
        two = await self.settle("Two", "600", [B, C])
        for kw in ({"game": one, "amount": 101}, {"game": one, "shown": 99}, {"shown": 1}):
            with self.assertRaises(staleAmount):
                mine.record(CHAT_ID, B["id"], "B", "x", **kw)
        mine.record(CHAT_ID, B["id"], "B", "x", one)
        with self.assertRaises(staleAmount):
            mine.record(CHAT_ID, B["id"], "B", "x", one)
        self.assertEqual({g["rollcall_id"]: g["amount"] for g in mine.games(CHAT_ID, B["id"])}, {two: 300})
        self.audit()

    async def test_the_web_says_the_same(self):
        from fastapi.testclient import TestClient
        from api.identity import issue_identity_token
        from api.main import app
        one = await self.settle("One", "300", [A, B, C], upi="amit@okaxis")
        two = await self.settle("Two", "600", [B, C], fined=[B])
        with patch.dict(os.environ, {"TELEGRAM_TOKEN": "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"}):
            base = f"/api/v1/web/group/{db.get_or_create_chat(CHAT_ID)['group_web_token']}/dues"
            web, tok = TestClient(app), issue_identity_token(B["id"])
            head = {"X-Identity-Token": tok}
            my = web.get(f"{base}/my", headers=head).json()
            self.assertEqual([(g["rollcall_id"], g["share"], g["fines"], g["amount"]) for g in my["games"]],
                             [(two, 300, 50, 350), (one, 100, 0, 100)])
            self.assertEqual(sum(g["amount"] for g in my["games"]), my["balance"])
            self.assertEqual([p["upi"] for p in my["games"][1]["payees"]], ["amit@okaxis"])
            qr = web.get(f"{base}/qr-token", headers=head).json()["token"]
            with patch("utils.card_gen.qr_png", wraps=__import__("utils.card_gen", fromlist=["x"]).qr_png) as png:
                r = web.get(f"{base}/qr", params={"id_token": qr, "amount": 100, "payee": 0, "game": one})
            self.assertEqual((r.status_code, png.call_args.args[0]), (200, "amit@okaxis"))

            def paid(**body):
                return web.post(f"{base}/self-paid", json={"id_token": tok, **body}).status_code
            self.assertEqual(paid(game=one, amount=500), 409)
            self.assertEqual(paid(game=one), 200)
            self.assertEqual(paid(game=one), 409)               # twice: never put on the other game
            self.assertEqual(self._balance(B["id"]), 350)
            with patch("api.routes.dues.check_web_admin_live", AsyncMock(return_value=False)):
                self.assertEqual(web.get(f"{base}/by-game", headers=head).status_code, 403)
            self.assertEqual(web.get(f"{base}/by-game").status_code, 401)
            db.set_web_admin(CHAT_ID, ADMIN_USER["id"], "Admin")
            db.set_web_admin_role(CHAT_ID, ADMIN_USER["id"], "owner")
            games = web.get(f"{base}/by-game", headers={"X-Identity-Token": issue_identity_token(ADMIN_USER["id"])}).json()["games"]
            self.assertEqual([(g["rollcall_id"], g["amount"], len(g["people"])) for g in games], [(two, 650, 2), (one, 200, 2)])
        self.audit()
