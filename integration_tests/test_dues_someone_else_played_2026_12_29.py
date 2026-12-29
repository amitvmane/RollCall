"""The owner's list after the 29 Dec deploy: people who played without voting,
amounts for one game, parts that add up, one payments message, slow taps."""
import asyncio
import logging
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

import chat_outbox
import data_audit
import db
from exceptions import incorrectParameter
from helpers import ADMIN_USER, CHAT_ID, USERS, make_call
from mock_helpers import get_mock_bot
from services import dues as dues_svc
from services import ghost as ghost_svc
from services import late_arrivals as late_svc
from services import players
from test_dues_one_message_2026_12_27 import MID, _Hub

A, B, C, D = USERS[:4]


class _Players(_Hub):

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from handlers import players as ph
        self.ph = ph
        ph._pending_player_input.clear()
        db.upsert_chat_member(CHAT_ID, D["id"], D["first_name"], D.get("username"))

    async def tap(self, data, user=ADMIN_USER, mid=MID):
        if data.startswith("played_"):
            await self.ph.played_callback(make_call(data, user, message_id=mid))
        else:
            await super().tap(data, user, mid)

    def names(self, rc):
        return {r.get("proxy_name") or r["first_name"] for r in db.get_rollcall_in_users(rc)}

    async def reply(self, text, to=MID):
        m = self.msg(text, ADMIN_USER)
        m.reply_to_message = type("R", (), {"message_id": to})()
        took = self.ph._is_player_reply(m)
        if took:
            await self.ph.player_name_reply(m)
        return took


class TestBeforeSettling(_Players):

    async def test_they_share_the_cost_and_can_be_undone(self):
        rc = await self._ended_game("Turf", "600", [A, B])
        players.add(CHAT_ID, rc, 1, "Admin", user_id=D["id"])
        done = players.add(CHAT_ID, rc, 1, "Admin", new_name="Raju")
        self.assertEqual(done, {"name": "Raju", "in_count": 4})
        p = dues_svc.game_preview(CHAT_ID, rc)
        self.assertEqual((p["in_count"], p["per_head"]), (4, 150))
        self.assertEqual({x["member_name"] for x in p["players"] if x["came"]}, {D["first_name"], "Raju"})
        players.remove(CHAT_ID, rc, "pRAJU", 1, "Admin")
        self.assertEqual(self.names(rc), {A["first_name"], B["first_name"], D["first_name"]})
        res = await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        self.assertEqual((res["in_count"], res["per_head"], self._balance(D["id"])), (3, 200, 200))
        self.assertIn(f"Also played: {D['first_name']}", dues_svc.closed_text(CHAT_ID, db.get_game_closure(rc)))
        with self.assertRaises(Exception):
            players.remove(CHAT_ID, rc, f"u{D['id']}", 1, "Admin")      # settled

    async def test_someone_who_dropped_out_goes_back_to_that_list(self):
        rc = await self._ended_game("Turf", "600", [A, B])
        db.add_or_update_user(rc, C["id"], C["first_name"], None, "out", "injured")
        players.add(CHAT_ID, rc, 1, "Admin", user_id=C["id"])
        self.assertIn(C["first_name"], self.names(rc))
        players.remove(CHAT_ID, rc, f"u{C['id']}", 1, "Admin")
        row = db.get_list_entry(rc, user_id=C["id"])
        self.assertEqual((row["status"], row["comment"]), ("out", "injured"))

    async def test_refused(self):
        rc = await self._ended_game("Turf", "600", [A, B])
        for who in (dict(user_id=A["id"]), dict(new_name="42"),
                    dict(user_id=999999), dict()):
            with self.assertRaises(Exception, msg=str(who)):
                players.add(CHAT_ID, rc, 1, "Admin", **who)
        with self.assertRaises(Exception):
            players.remove(CHAT_ID, rc, f"u{A['id']}", 1, "Admin")      # voted IN: never touched
        players.add(CHAT_ID, rc, 1, "Admin", user_id=D["id"])
        dues_svc.set_collector(CHAT_ID, "", False, 1, "Admin", rollcall_id=rc, known_identity=D["id"])
        with self.assertRaisesRegex(incorrectParameter, "collector"):
            players.remove(CHAT_ID, rc, f"u{D['id']}", 1, "Admin")

    async def test_a_guest_in_other_capitals_is_the_same_guest(self):
        rc = await self._ended_game("Turf", "600", [A])
        players.add(CHAT_ID, rc, 1, "Admin", new_name="Raju")
        with self.assertRaises(incorrectParameter):
            players.add(CHAT_ID, rc, 1, "Admin", new_name="RAJU")
        self.assertEqual(self.names(rc), {A["first_name"], "Raju"})

    async def test_a_late_fine_first_becomes_a_late_arrival(self):
        rc = await self._ended_game("Turf", "600", [A, B])
        dues_svc.save_penalties(CHAT_ID, rc, [({"_identity": D["id"], "member_name": D["first_name"]}, "late_short")],
                                1, "Admin")
        self.assertEqual(late_svc.late_keys(rc), set())
        players.add(CHAT_ID, rc, 1, "Admin", user_id=D["id"])
        self.assertEqual(late_svc.late_keys(rc), {f"u{D['id']}"})
        with self.assertRaisesRegex(incorrectParameter, "penalty"):
            players.remove(CHAT_ID, rc, f"u{D['id']}", 1, "Admin")

    async def test_the_game_counts_and_an_old_absence_is_forgiven_once(self):
        rc = await self._ended_game("Turf", "600", [A, B])
        db.mark_rollcall_absent_done(rc)
        db.increment_ghost_count(CHAT_ID, D["id"], D["first_name"])
        db.increment_ghost_count(CHAT_ID, D["id"], D["first_name"])
        with patch("rollcall_manager.RollCallManager.get_ghost_tracking_enabled", return_value=True):
            players.add(CHAT_ID, rc, 1, "Admin", user_id=D["id"])
            await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
            self.assertEqual(db.get_ghost_count(CHAT_ID, D["id"]), 1)
            dues_svc.cancel_game_credit(CHAT_ID, rc, 1, "Admin")
            await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        self.assertEqual(db.get_ghost_count(CHAT_ID, D["id"]), 1)
        self.assertEqual(data_audit.check_money(CHAT_ID), [])


class TestTelegram(_Players):

    async def test_from_the_card_the_penalties_and_by_name(self):
        rc = await self._ended_game("Turf", "600", [A, B])
        self.quiet()
        await self.tap("dueshub:settle")
        await self.tap(self.button("played_l:"))
        text, buttons = self.screen()
        self.assertIn("2 players now", text)
        await self.tap(next(d for t, d in buttons.items() if D["first_name"] in t))
        text, buttons = self.screen()
        self.assertIn("3 players now", text)
        off = next(d for t, d in buttons.items() if "tap to take off" in t)
        await self.tap(self.button("played_n:"))
        self.assertFalse(await self.reply("see you all tomorrow", to=1), "an ordinary message became a player")
        self.assertTrue(await self.reply("Raju"))
        self.assertIn("4 players now", self.screen()[0])
        await self.tap(off)
        self.assertEqual(self.names(rc), {A["first_name"], B["first_name"], "Raju"})
        await self.tap(self.button("settle_pen:"))                      # back where they came from
        self.assertIn("Raju", {m["member_name"] for m in self.pen._sessions[(CHAT_ID, MID)].members})
        await self.tap(self.button("pen_d:"))
        self.assertIn("₹600 ÷ 3 players", self.screen()[0])
        self.assertIn("Also played: Raju", self.screen()[0])
        self.assertEqual(self.sent_count(), 0, self.sent_texts())

    async def test_a_doubtful_name_is_asked_again(self):
        """The owner's guest naming rules hold here too."""
        db.upsert_chat_member(CHAT_ID, D["id"], D["first_name"], D.get("username"))
        rc = await self._ended_game("Turf", "600", [A, B])
        await self.hub.show(CHAT_ID, MID, "card", rc)
        await self.tap(self.button("played_l:"))
        await self.tap(self.button("played_n:"))
        for doubtful in ("+1", D["first_name"]):
            self.quiet()
            self.assertTrue(await self.reply(doubtful))
            said = self.sent_texts()[-1]
            self.assertNotIn("{cmd}", said)
            self.assertNotIn("/sif", said)
            self.assertEqual(self.names(rc), {A["first_name"], B["first_name"]}, said)
        self.assertTrue(await self.reply("Raju"), "the question stays open")
        self.assertIn("Raju", self.names(rc))

    async def test_a_late_newcomer_pays_the_fine_and_the_ground(self):
        rc = await self._ended_game("Turf", "600", [A, B])
        await self.tap("dueshub:settle")
        from utils.text import callback_key
        await self.tap(f"pen_t:{rc}:{callback_key('late_short')}")
        await self.tap(f"pen_m:{rc}:0:p")
        self.assertIn("share the ground cost", self.screen()[0])
        await self.tap(f"pen_p:{rc}:u{D['id']}:p")
        await self.tap(f"pen_a:{rc}")
        self.assertEqual(self._balance(D["id"]), 50)
        self.assertEqual(late_svc.late_keys(rc), {f"u{D['id']}"})
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        self.assertEqual(self._balance(D["id"]), 250)

    async def test_nobody_voted_but_someone_played(self):
        rc = await self._ended_game("Turf", "600", [])
        db.upsert_chat_member(CHAT_ID, A["id"], A["first_name"], None)
        await self.hub.show(CHAT_ID, MID, "card", rc)
        await self.tap(self.button("played_l:"))
        await self.tap(f"played_a:{rc}:u{A['id']}:0:c")
        await self.tap(self.button("setcol_b:"))
        self.assertIn("÷ 1 player", self.screen()[0])

    async def test_a_settled_game_charges_them_and_counts_it(self):
        rc = await self._ended_game("Turf", "600", [A, B])
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        await self.tap(f"dueshub:game:{rc}")
        await self.tap(self.button("played_l:"))
        await self.tap(f"played_a:{rc}:u{D['id']}:0:g")
        self.assertEqual((self._balance(D["id"]), self._balance(A["id"])), (300, 300))
        self.assertIn(D["first_name"], self.names(rc))
        await self.tap(self.button("played_n:"))
        self.assertTrue(await self.reply("Raju"))
        self.assertEqual(db.get_dues_balance(CHAT_ID, member_name="Raju"), 300)
        dues_svc.cancel_game_credit(CHAT_ID, rc, 1, "Admin")
        self.assertEqual(dues_svc.game_preview(CHAT_ID, rc)["per_head"], 150)      # split again: all four
        self.assertEqual(data_audit.check_money(CHAT_ID), [])

    async def test_members_cannot(self):
        rc = await self._ended_game("Turf", "600", [A])
        with patch.object(self.ph, "is_chat_admin", AsyncMock(return_value=False)):
            await self.tap(f"played_a:{rc}:u{D['id']}:0:c", user=B)
        self.assertEqual(self.names(rc), {A["first_name"]})
        self.assertIn("Admins only", self.alert())

    async def test_who_collects_says_what_to_do(self):
        rc = await self._ended_game("<Empty>", "600", [A, B])
        await self.tap(f"setcol_l:{rc}")
        self.assertIn("Tap a name", self.screen()[0])
        self.assertNotIn("Empty", self.screen()[0])
        self.assertIn("Game of", self.screen()[0])
        await self.start_rc("Guests")
        await self.set_in_for(self.msg("/sif Mohan"))
        rc = self.rc(0).id
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        db.update_chat_settings(CHAT_ID, collector_rotation=True)
        self.assertEqual(self.hub._collector(CHAT_ID, dues_svc.game_preview(CHAT_ID, rc)), "none, only guests played")
        await self.tap(f"setcol_l:{rc}")
        self.assertIn("only guests", self.screen()[0])
        self.assertTrue(self.button("played_l:"))


class TestOneGamesAmounts(_Players):

    async def _two_games(self):
        """Old: A, B, C owe 100. New: A, B owe 300, B is fined 50."""
        old = await self._ended_game("Old", "300", [A, B, C])
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=old)
        new = await self._ended_game("New", "600", [A, B])
        dues_svc.save_penalties(CHAT_ID, new, [({"_identity": B["id"], "member_name": B["first_name"]}, "late_short")],
                                1, "Admin")
        res = await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=new)
        await self.h._finish_settle_dues(CHAT_ID, res)
        mid = next(m for (c, m), s in self.pay._sessions.items() if s.game == new)
        return old, new, mid

    async def test_game_by_game_adds_up(self):
        old, new, _ = await self._two_games()
        self.assertEqual([(g["rollcall_id"], g["share"], g["fines"], g["amount"]) for g in dues_svc.by_game(CHAT_ID, B["id"])],
                         [(new, 300, 50, 350), (old, 100, 0, 100)])
        self.assertEqual(self._balance(B["id"]), 450)

    async def test_the_post_is_about_that_game_and_past_dues_open(self):
        old, new, mid = await self._two_games()
        text, kb = self.pay._list_now(self.pay._sessions[(CHAT_ID, mid)])
        self.assertIn("Who still owes* — 2, ₹650 for this game", text)
        await self.tap(f"pay_past:{new}", user=C, mid=mid)          # anyone may look
        text, buttons = self.screen()
        self.assertIn("Past dues* — 3, ₹300 from before this game", text)
        self.assertRegex(text, r"\*Old\*: .*₹100.*₹100.*₹100")
        await self.tap(self.button("pay_now:"), user=C, mid=mid)
        self.assertIn("for this game", self.screen()[0])

    async def test_past_dues_close_by_themselves(self):
        import live_sync
        old, new, mid = await self._two_games()
        await self.tap(f"pay_past:{new}", mid=mid)
        post = self.pay._sessions[(CHAT_ID, mid)]
        await live_sync.sync_chat(CHAT_ID)
        self.assertIn("Past dues*", post.drawn[0])
        post.past_at -= 600
        await live_sync.sync_chat(CHAT_ID)
        self.assertIn("for this game", post.drawn[0])

    async def test_marking_a_person_pays_that_game_only(self):
        old, new, mid = await self._two_games()
        i = next(i for i, r in enumerate(self.pay._sessions[(CHAT_ID, mid)].balances) if r["user_id"] == B["id"])
        await self.tap(f"pay_pick:{i}:u{B['id']}", mid=mid)
        text, buttons = self.screen()
        self.assertIn("owes ₹350 for this game", text)
        self.assertIn("New: ₹300 + ₹50 fine", text)
        self.assertTrue(any("All dues, past too: ₹450" in t for t in buttons), buttons)
        await self.tap(self.button("pay_full:"), mid=mid)
        self.assertEqual([(g["rollcall_id"], g["amount"]) for g in dues_svc.by_game(CHAT_ID, B["id"])], [(old, 100)])
        self.assertEqual(data_audit.check_money(CHAT_ID), [])

    async def test_ive_paid_is_for_that_game(self):
        old, new, mid = await self._two_games()
        await self.tap(f"duespay:paid:{new}", user=B, mid=mid)
        self.assertIn("Past dues: ₹100", self.alert())
        self.assertLessEqual(len(self.alert()), 200)
        self.assertEqual(self._balance(B["id"]), 450)
        await self.tap(f"duespay:paid:{new}", user=B, mid=mid)
        self.assertEqual(self._balance(B["id"]), 100)
        self.assertEqual(dues_svc.by_game(CHAT_ID, B["id"])[0]["rollcall_id"], old)

    async def test_a_restart_keeps_past_dues_open(self):
        old, new, mid = await self._two_games()
        await self.tap(f"pay_past:{new}", mid=mid)
        call = make_call(self.button("pay_pick:"), ADMIN_USER, message_id=mid)
        call.message.reply_markup = self.last_edited_markup()
        self.pay._sessions.clear()
        await self.pay.payment_panel_callback(call)
        self.assertIn("from before this game", self.screen()[0])


class TestPartsAddUp(_Players):

    async def test_a_guest_renamed_only_in_capitals_is_counted_once(self):
        from services import rename
        rc = await self._ended_game("Turf", "600", [A])
        db.add_or_update_proxy_user(rc, "raju", "in", "")
        dues_svc.adjust_dues(CHAT_ID, "raju", 115, "old", 1, "Admin", known_identity="raju")
        await rename.rename(CHAT_ID, "Raju", guest="raju", admin_user_id=1, admin_name="Admin")
        rows = db.get_dues_entries(CHAT_ID, member_name="Raju", limit=100)
        self.assertEqual([r["amount"] for r in rows], [115])
        self.assertEqual(db.get_dues_balance(CHAT_ID, member_name="Raju"), 115)
        self.assertEqual(sum(p["amount"] for p in dues_svc.payees(CHAT_ID, None, "Raju")), 115)
        self.assertEqual(data_audit.check_money(CHAT_ID), [])

    async def test_the_nightly_check_bites(self):
        dues_svc.adjust_dues(CHAT_ID, A["first_name"], 115, "old", 1, "Admin", known_identity=A["id"])
        self.assertEqual(data_audit.check_money(CHAT_ID), [])
        twice = [{"rollcall_id": None, "label": "Other", "share": 230, "fines": 0, "amount": 230}]
        with patch("services.dues.by_game", return_value=twice):
            self.assertTrue(any("adds up to" in f for f in data_audit.check_money(CHAT_ID)))


class TestOneMessageForPayments(_Players):

    async def test_a_restart_keeps_the_same_message(self):
        dues_svc.adjust_dues(CHAT_ID, A["first_name"], 200, "old", 1, "Admin", known_identity=A["id"])

        async def pay():
            await self.pay.post_payment(CHAT_ID, dues_svc.mark_paid(
                CHAT_ID, "", 1, "Amit", amount=100, is_admin=True, known_identity=A["id"], receiver="fund"))
        self.quiet()
        await pay()
        self.pay._receipts.clear()
        await pay()
        self.assertEqual(self.sent_count(), 1)
        self.assertIn("₹200 in all", get_mock_bot().edit_message_text.call_args.args[0])
        self.assertIn("noted by Amit", get_mock_bot().edit_message_text.call_args.args[0])


class TestSlowTaps(_Players):

    async def test_a_tap_answer_that_fails_never_stops_the_button(self):
        async def never():
            await asyncio.sleep(60)

        async def old():
            raise Exception("Bad Request: query is too old and response timeout expired")
        with patch.object(chat_outbox, "TAP_ANSWER_WAIT", 0.01), self.assertLogs(level=logging.WARNING):
            self.assertFalse(await chat_outbox.answer_tap(never))
            self.assertFalse(await chat_outbox.answer_tap(old))

        async def fine():
            return True
        self.assertTrue(await chat_outbox.answer_tap(fine))


class TestWeb(_Players):

    def post(self, path, **body):
        import os
        from fastapi.testclient import TestClient
        from api.identity import issue_identity_token
        from api.main import app
        with patch.dict(os.environ, {"TELEGRAM_TOKEN": "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"}):
            db.set_web_admin(CHAT_ID, ADMIN_USER["id"], "Admin")
            db.set_web_admin_role(CHAT_ID, ADMIN_USER["id"], "owner")
            gt = db.get_or_create_chat(CHAT_ID)["group_web_token"]
            return TestClient(app).post(f"/api/v1/web/group/{gt}/dues{path}", json={
                "id_token": issue_identity_token(body.pop("by", ADMIN_USER["id"])), **body})

    async def test_add_take_off_and_after_settling(self):
        rc = await self._ended_game("Turf", "600", [A, B])
        r = self.post(f"/game/{rc}/player", new_name="Raju")
        self.assertEqual((r.status_code, r.json()), (200, {"name": "Raju", "in_count": 3}))
        self.assertEqual(self.post(f"/game/{rc}/player", user_id=D["id"]).json()["in_count"], 4)
        key = next(p["came"] for p in dues_svc.game_preview(CHAT_ID, rc)["players"] if p["member_name"] == "Raju")
        self.assertEqual(self.post(f"/game/{rc}/player/remove", key=key).json()["in_count"], 3)
        self.assertGreaterEqual(self.post(f"/game/{rc}/player", user_id=A["id"]).status_code, 400)
        with patch("api.routes.dues._require_admin", AsyncMock(side_effect=HTTPException(403))):
            self.assertEqual(self.post(f"/game/{rc}/player", new_name="X").status_code, 403)
            self.assertEqual(self.post(f"/game/{rc}/player/remove", key="x").status_code, 403)
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        self.assertGreaterEqual(self.post(f"/game/{rc}/player", new_name="Late").status_code, 400)
        r = self.post("/add-adhoc", member_name="Late", new_name="Late", rollcall_id=rc)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(db.get_dues_balance(CHAT_ID, member_name="Late"), 200)
