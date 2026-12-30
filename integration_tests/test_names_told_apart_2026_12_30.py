"""Two people of one name are never confused (owner, 2026-12-30): somebody
without a username isn't added next to a namesake, a guest needs another name,
and every list and money message shows the username in brackets."""
import os
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import db
from exceptions import incorrectParameter, nameTaken
from helpers import ADMIN_USER, CHAT_ID, USERS, IntegrationBase
from mock_helpers import get_mock_bot
from services import dues, players
from utils.names import person_label

BOT_TOKEN = "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"
K = {"id": 701, "first_name": "Amit", "last_name": None, "username": "amit_k"}
S = {"id": 702, "first_name": "AMIT", "last_name": None, "username": "amit_s"}
BARE = {"id": 703, "first_name": "amit", "last_name": None, "username": None}


class _Base(IntegrationBase):
    def names(self, which="inList"):
        return [u.name for u in getattr(self.rc(0), which)]

    def ids(self):
        return [u.user_id for u in self.rc(0).allNames]


class TestVoting(_Base):
    async def test_usernames_in_brackets_on_the_list(self):
        await self.start_rc("Sunday")
        await self.vote_in(K)
        self.assertEqual(self.names(), ["Amit"])        # alone: nothing to tell apart
        await self.vote_in(S)
        self.assertEqual(self.names(), ["Amit (amit_k)", "AMIT (amit_s)"])
        self.assertTrue(any("AMIT (amit" in t for t in self.sent_texts()), self.sent_texts())
        await self.vote_out(K)
        self.assertEqual(self.names("outList"), ["Amit (amit_k)"])

    async def test_waiting_line_names_the_right_one(self):
        await self.start_rc("Sunday")
        await self.wait_limit(self.msg("/set_limit 1", ADMIN_USER))
        await self.vote_in(K)
        await self.vote_in(S)
        self.assertTrue(any("AMIT (amit_s) → WAITING" in t for t in self.sent_texts()), self.sent_texts())

    async def test_without_a_username_every_vote_is_refused_with_what_to_do(self):
        await self.start_rc("Sunday")
        await self.vote_in(K)
        for vote in (self.vote_in, self.vote_out, self.vote_maybe):
            await vote(BARE)
            self.assertIn("Set a username in Telegram", self.sent_texts()[-1])
        self.assertEqual(self.ids(), [K["id"]])
        await self.vote_in({**BARE, "username": "amit_new"})
        self.assertEqual(self.names(), ["Amit (amit_k)", "amit (amit_new)"])

    async def test_someone_already_listed_can_always_change_their_answer(self):
        await self.start_rc("Sunday")
        await self.vote_in(BARE)
        await self.vote_in(K)
        await self.vote_out(BARE)
        self.assertEqual([u.user_id for u in self.rc(0).outList], [BARE["id"]])

    async def test_panel_tap_is_refused_in_a_pop_up(self):
        rc = await self.start_rc("Sunday")
        await self.vote_in(K)
        bot = get_mock_bot()
        with patch.object(bot, "answer_callback_query", AsyncMock()) as answer:
            await self.callback_handler(self.call(f"btn_in_1_{rc.id}", BARE))
        self.assertIn("username", str(answer.call_args))
        self.assertTrue(answer.call_args.kwargs.get("show_alert"))
        self.assertEqual(self.ids(), [K["id"]])

    async def test_a_guest_needs_another_name(self):
        await self.start_rc("Sunday")
        await self.vote_in(K)
        for cmd, f in (("sif", self.set_in_for), ("sof", self.set_out_for), ("smf", self.set_maybe_for)):
            await f(self.msg(f"/{cmd} amit", ADMIN_USER))
            self.assertIn("different name", self.sent_texts()[-1])
        self.assertEqual(self.ids(), [K["id"]])
        await self.set_in_for(self.msg("/sif Amit-K", ADMIN_USER))
        self.assertEqual(self.names(), ["Amit", "Amit-K"])


class TestWeb(_Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": BOT_TOKEN}))
        from api.identity import issue_identity_token
        from api.main import app
        self.http, self.token = TestClient(app), issue_identity_token

    async def test_vote_refused_and_their_own_guest_entry_kept(self):
        rc = await self.start_rc("Sunday")
        await self.vote_in(K)
        for body in ({"name": "Amit", "vote": "in"},
                     {"name": "Amit", "vote": "in", "id_token": self.token(BARE["id"])}):
            r = self.http.post(f"/api/v1/web/{self.rc(0).web_token}/vote", json=body)
            self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(self.ids(), [K["id"]])

    async def test_their_own_web_guest_entry_doesnt_stand_in_their_way(self):
        await self.start_rc("Sunday")
        url = f"/api/v1/web/{self.rc(0).web_token}/vote"
        self.assertEqual(self.http.post(url, json={"name": "Amit", "vote": "in"}).status_code, 200)
        r = self.http.post(url, json={"name": "Amit", "vote": "in", "id_token": self.token(BARE["id"])})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn(BARE["id"], self.ids())


class TestDues(_Base):
    async def _game(self, *who, guests=()):
        db.update_chat_settings(CHAT_ID, dues_enabled=1, upi_vpa="club@upi")
        for u in who:
            db.upsert_chat_member(CHAT_ID, u["id"], u["first_name"], u["username"])
        rc = await self.start_rc("Sunday")
        for g in guests:
            await self.set_in_for(self.msg(f"/sif {g}", ADMIN_USER))
        for u in who:
            await self.vote_in(u)
        rc_id = self.rc(0).id
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        dues.set_game_fee(CHAT_ID, rc_id, "300", ADMIN_USER["id"], "Admin")
        return rc_id

    async def test_every_dues_text_says_which_amit(self):
        rc_id = await self._game(K, S, USERS[0])
        dues.seed_default_penalty_tiers(CHAT_ID)
        tier = db.get_penalty_tiers(CHAT_ID)[0]["name"]
        dues.charge_tier(CHAT_ID, rc_id, tier, [{"_identity": S["id"], "member_name": S["first_name"]}], 1, "Admin")
        dues.set_collector(CHAT_ID, "Amit", None, 1, "Admin", rollcall_id=rc_id, known_identity=K["id"])
        p = dues.game_preview(CHAT_ID, rc_id)
        self.assertEqual([x["label"] for x in p["players"]], ["Amit (amit_k)", "AMIT (amit_s)", "User1"])
        self.assertEqual([x["label"] for x in p["penalties"]], ["AMIT (amit_s)"])
        self.assertEqual(p["collector_name"], "Amit (amit_k)")
        await dues.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc_id)
        self.assertEqual({b["label"] for b in db.get_all_dues_balances(CHAT_ID)},
                         {"Amit (amit_k)", "AMIT (amit_s)", "User1"})
        self.assertIn("Amit (amit_k)", [x["to"] for x in dues.payees(CHAT_ID, USERS[0]["id"])])
        res = dues.mark_paid(CHAT_ID, S["first_name"], 1, "Admin", known_identity=S["id"], is_admin=True)
        self.assertIn("AMIT (amit", res["announcement"])
        self.assertIn("AMIT (amit", res["receipt"])

    async def test_a_typed_name_that_fits_two_people_moves_no_money(self):
        await self._settled(K, S)
        before = len(db.get_dues_entries(CHAT_ID, limit=100))
        with self.assertRaises(incorrectParameter) as cm:
            dues.mark_paid(CHAT_ID, "amit", 1, "Admin", is_admin=True)
        self.assertIn("amit_k", str(cm.exception))
        self.assertIn("amit_s", str(cm.exception))
        self.assertEqual(len(db.get_dues_entries(CHAT_ID, limit=100)), before)
        self.assertEqual(dues.mark_paid(CHAT_ID, "@amit_s", 1, "Admin", is_admin=True)["user_id"], S["id"])

    async def test_a_guest_and_a_member_of_one_name(self):
        await self._settled(K, USERS[0], guests=["Amit"])
        with self.assertRaises(incorrectParameter) as cm:
            dues.mark_paid(CHAT_ID, "Amit", 1, "Admin", is_admin=True)
        self.assertIn("Amit (guest)", str(cm.exception))
        self.assertIn("@amit_k", str(cm.exception))
        self.assertEqual(dues.mark_paid(CHAT_ID, "@amit_k", 1, "Admin", is_admin=True)["user_id"], K["id"])
        self.assertIn("Amit (guest)", {b["label"] for b in db.get_all_dues_balances(CHAT_ID)})

    async def _settled(self, *who, guests=()):
        rc_id = await self._game(*who, guests=guests)
        await dues.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc_id)
        return rc_id

    async def test_someone_else_played_needs_their_own_name(self):
        rc_id = await self._game(K, USERS[0])
        with self.assertRaises(nameTaken):
            players.add(CHAT_ID, rc_id, 1, "Admin", new_name="amit")
        self.assertEqual(players.add(CHAT_ID, rc_id, 1, "Admin", new_name="Amit-K")["in_count"], 3)
        await dues.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc_id)
        with self.assertRaises(nameTaken):
            dues.add_adhoc(CHAT_ID, "x", 1, "Admin", rollcall_id=rc_id, new_name="AMIT")

    async def test_two_without_a_username_keep_their_numbers(self):
        for uid in (801, 802):
            db.upsert_chat_member(CHAT_ID, uid, "Ravi", None)
        for uid, want in ((802, "Ravi (2)"), (801, "Ravi (1)")):
            self.assertEqual(person_label(CHAT_ID, uid, "Ravi"), want)
        self.assertEqual(person_label(CHAT_ID, None, "Ravi"), "Ravi (guest)")
        self.assertEqual(person_label(CHAT_ID, None, "Mohan"), "Mohan")
