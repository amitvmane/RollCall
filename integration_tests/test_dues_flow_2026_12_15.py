"""
Dues flow fixes (2026-12-15), against a real database:

  1. Web "Close game" names the game by id — it never ends or settles an
     open rollcall, and last week's game can be settled while next week's
     is open.
  2. A game that ended without a fee can be given one and settled (both
     surfaces); /ef only ever reached open rollcalls.
  3. /my_dues: "All settled" at zero (was "₹0 credit"), readable entry labels.
  4. Where to pay = the collector of the latest game you played.
  5–6. Web parity: waive / adjust / reimburse by id, penalties, collector
     and reversal per game; Telegram settle card gains the collector picker.
  7. /dues hub; rarely used dues commands are typed-only.
  8. "Who still owes" panel after settling; collectors can use it.
  9. "✅ I've paid" under a dues reminder DM.
"""
import os
from unittest.mock import patch

from fastapi.testclient import TestClient

import db
from services import dues as dues_svc
from helpers import IntegrationBase, CHAT_ID, ADMIN_USER, USERS, make_call
from mock_helpers import get_mock_bot

BOT_TOKEN = "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"


def _enable_dues(upi="group@upi", step=10, tiers=True):
    db.get_or_create_chat(CHAT_ID)
    db.update_chat_settings(CHAT_ID, dues_enabled=1, dues_round_step=step, upi_vpa=upi)
    if tiers:
        dues_svc.seed_default_penalty_tiers(CHAT_ID)


def _datas(markup):
    """callback_data of every button, whether the keyboard is rows or flat."""
    out = []
    for item in markup.keyboard:
        for b in (item if isinstance(item, (list, tuple)) else [item]):
            out.append(b.callback_data)
    return out


class _Base(IntegrationBase):

    async def _ended_game(self, title, fee, players):
        rc = await self.start_rc(title)
        if fee is not None:
            rc.event_fee = fee
            rc.save()
        for u in players:
            await self.vote_in(u)
        rc_id = rc.id
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        return rc_id

    def _balance(self, uid):
        return db.get_dues_balance(CHAT_ID, user_id=uid)


class _WebBase(_Base):

    def setUp(self):
        super().setUp()
        from api.main import app
        from api.rate_limit import reset_buckets_for_tests
        reset_buckets_for_tests()
        self.client = TestClient(app)
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": BOT_TOKEN}))
        _enable_dues()
        from services.web import get_group_web_token
        self.gt = db.get_or_create_chat(CHAT_ID).get("group_web_token") or get_group_web_token(CHAT_ID)

    def _tok(self, uid=None):
        from api.identity import issue_identity_token
        return issue_identity_token(uid or ADMIN_USER["id"])

    def get(self, path, **params):
        return self.client.get(f"/api/v1/web/group/{self.gt}/dues{path}", params=params,
                               headers={"X-Identity-Token": self._tok()})

    def post(self, path, body, uid=None):
        return self.client.post(f"/api/v1/web/group/{self.gt}/dues{path}",
                                json={**body, "id_token": self._tok(uid)})


# ── 1. web close by id ─────────────────────────────────────────────────────

class TestWebCloseById(_WebBase):

    async def test_settles_last_weeks_game_while_next_weeks_is_open(self):
        old = await self._ended_game("Last week", "300", USERS[:3])
        nxt = await self.start_rc("Next week")
        nxt.event_fee = "500"
        nxt.save()
        await self.vote_in(USERS[5])

        games = self.get("/unsettled").json()["games"]
        self.assertEqual([g["rollcall_id"] for g in games], [old], "only ended games are offered")

        r = self.post("/close-game", {"rollcall_id": old, "subsidy": 0})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["title"], "Last week")
        self.assertIsNotNone(db.get_game_closure(old))
        self.assertIsNotNone(self.rc(0), "the open rollcall was not ended")
        self.assertEqual(self.rc(0).title, "Next week")
        self.assertIsNone(db.get_game_closure(nxt.id))
        self.assertEqual(self._balance(USERS[0]["id"]), 100)

    async def test_refuses_an_open_rollcall_by_id(self):
        _ = await self._ended_game("Played", "300", USERS[:3])
        nxt = await self.start_rc("Open one")
        nxt.event_fee = "300"
        nxt.save()
        await self.vote_in(USERS[5])
        r = self.post("/close-game", {"rollcall_id": nxt.id, "subsidy": 0})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertIsNotNone(self.rc(0))


# ── 2. a game that ended without a fee ─────────────────────────────────────

class TestMissingFeeTelegram(_Base):

    def setUp(self):
        super().setUp()
        _enable_dues(tiers=False)

    async def test_ask_for_the_cost_then_settle(self):
        from handlers.dues import settle_fee_callback, settle_subsidy_reply, settle_confirm_callback, show_settle_confirm
        rc_id = await self._ended_game("No fee", None, USERS[:3])
        get_mock_bot().send_message.reset_mock()
        await show_settle_confirm(CHAT_ID, rc_id, "No fee")
        self.assertTrue(any("no ground cost" in t for t in self.sent_texts()), self.sent_texts())
        datas = _datas(self.last_sent_markup())
        self.assertIn(f"settle_fee:{rc_id}", datas)
        self.assertFalse(any(d.startswith("settle_confirm") for d in datas), "no ₹0 close buttons")

        await settle_fee_callback(self.call(f"settle_fee:{rc_id}"))
        await settle_subsidy_reply(self.msg("600"))
        self.assertTrue(any("₹200/head" in t for t in self.edited_texts()), self.edited_texts())
        await settle_confirm_callback(self.call(f"settle_confirm:{rc_id}:0"))
        closure = db.get_game_closure(rc_id)
        self.assertEqual(closure["ground_cost"], 600)
        self.assertEqual(self._balance(USERS[1]["id"]), 200)

    async def test_fee_is_refused_for_open_and_settled_games(self):
        from exceptions import incorrectParameter, duesGameAlreadyClosed
        rc_id = await self._ended_game("Paid", "300", USERS[:3])
        await dues_svc.close_game(CHAT_ID, 0, ADMIN_USER["id"], "Admin", target_rollcall_id=rc_id)
        with self.assertRaises(duesGameAlreadyClosed):
            dues_svc.set_game_fee(CHAT_ID, rc_id, "400", ADMIN_USER["id"], "Admin")
        rc = await self.start_rc("Open")
        with self.assertRaises(incorrectParameter):
            dues_svc.set_game_fee(CHAT_ID, rc.id, "400", ADMIN_USER["id"], "Admin")
        other = await self._ended_game("Unread fee", None, USERS[:2])
        with self.assertRaises(incorrectParameter):
            dues_svc.set_game_fee(CHAT_ID, other, "1.2k", ADMIN_USER["id"], "Admin")


class TestMissingFeeWeb(_WebBase):

    async def test_set_fee_then_close(self):
        rc_id = await self._ended_game("No fee web", None, USERS[:4])
        p = self.get(f"/game/{rc_id}").json()
        self.assertTrue(p["needs_fee"])
        r = self.post(f"/game/{rc_id}/fee", {"fee": "₹1,000"})
        self.assertEqual(r.status_code, 200, r.text)
        p = self.get(f"/game/{rc_id}").json()
        self.assertFalse(p["needs_fee"])
        self.assertEqual(p["per_head"], 250)
        r = self.post("/close-game", {"rollcall_id": rc_id, "subsidy": 0})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._balance(USERS[3]["id"]), 250)


# ── 3 + 4. /my_dues ────────────────────────────────────────────────────────

class TestMyDues(_Base):

    def setUp(self):
        super().setUp()
        _enable_dues()

    async def test_paid_off_says_all_settled_with_readable_labels(self):
        rc_id = await self._ended_game("G", "300", USERS[:3])
        await dues_svc.close_game(CHAT_ID, 0, ADMIN_USER["id"], "Admin", target_rollcall_id=rc_id)
        dues_svc.mark_paid(CHAT_ID, "User1", ADMIN_USER["id"], "Admin", is_admin=True,
                           known_identity=USERS[0]["id"])
        get_mock_bot().send_message.reset_mock()
        await self.dues_my_dues(self.msg("/my_dues", USERS[0]))
        text = self.sent_texts()[-1]
        self.assertIn("All settled", text)
        self.assertNotIn("credit", text)
        self.assertIn("Game share", text)
        self.assertNotIn(" share", text.replace("Game share", ""))

    async def test_pay_the_collector_of_your_last_game(self):
        rc_id = await self._ended_game("Collected", "300", USERS[:3])
        dues_svc.set_collector(CHAT_ID, "", False, ADMIN_USER["id"], "Admin",
                               collector_upi="coll@okaxis", rollcall_id=rc_id,
                               known_identity=USERS[2]["id"])
        await dues_svc.close_game(CHAT_ID, 0, ADMIN_USER["id"], "Admin", target_rollcall_id=rc_id)
        get_mock_bot().send_message.reset_mock()
        await self.dues_my_dues(self.msg("/my_dues", USERS[0]))
        text = self.sent_texts()[-1]
        self.assertIn("coll@okaxis", text)
        self.assertIn("User3", text)
        self.assertNotIn("group@upi", text)


# ── 5–6. web parity ────────────────────────────────────────────────────────

class TestWebParity(_WebBase):

    async def _settled(self):
        rc_id = await self._ended_game("Parity", "300", USERS[:3])
        await dues_svc.close_game(CHAT_ID, 0, ADMIN_USER["id"], "Admin", target_rollcall_id=rc_id)
        return rc_id

    async def test_waive_adjust_reimburse_by_id(self):
        await self._settled()
        uid = USERS[0]["id"]
        self.assertEqual(self.post("/waive", {"member_name": "x", "user_id": uid, "amount": 30}).status_code, 200)
        self.assertEqual(self._balance(uid), 70)
        r = self.post("/adjust", {"member_name": "x", "user_id": uid, "amount": -20, "reason": "fix"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._balance(uid), 50)
        self.assertEqual(self.post("/reimburse", {"member_name": "x", "user_id": uid, "amount": 50}).status_code, 200)
        self.assertEqual(self._balance(uid), 0)
        self.assertEqual(self._balance(USERS[1]["id"]), 100, "nobody else touched")
        r = self.post("/waive", {"member_name": "x", "user_id": 424242, "amount": 10})
        self.assertEqual(r.status_code, 404, "an id with no record here is refused")

    async def test_penalty_on_a_game_records_late_and_refuses_strangers(self):
        rc_id = await self._ended_game("Pen", "300", USERS[:3])
        tiers = self.get(f"/game/{rc_id}").json()["tiers"]
        late = next(t for t in tiers if t["late"])
        r = self.post(f"/game/{rc_id}/penalty", {"tier_name": late["name"], "user_id": USERS[1]["id"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._balance(USERS[1]["id"]), late["amount"])
        from services import late_arrivals as late_svc
        self.assertIn(f"u{USERS[1]['id']}", late_svc.late_keys(rc_id))
        r = self.post(f"/game/{rc_id}/penalty", {"tier_name": late["name"], "user_id": USERS[7]["id"]})
        self.assertEqual(r.status_code, 404, "not IN for this game")

    async def test_collector_is_set_on_that_game_not_the_open_one(self):
        rc_id = await self._ended_game("Col", "300", USERS[:3])
        nxt = await self.start_rc("Open")
        r = self.post(f"/game/{rc_id}/collector", {"user_id": USERS[2]["id"], "paid_ground": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(db.get_rollcall(rc_id)["collector_uid"], USERS[2]["id"])
        self.assertIsNone(db.get_rollcall(nxt.id).get("collector_uid"))
        self.post("/close-game", {"rollcall_id": rc_id, "subsidy": 0})
        self.assertEqual(self._balance(USERS[2]["id"]), 100 - 300, "fronted the ground: credited")

    async def test_reverse_a_settled_game(self):
        rc_id = await self._settled()
        closures = self.get("/closures").json()["closures"]
        self.assertEqual(closures[0]["rollcall_id"], rc_id)
        r = self.post("/cancel-game", {"rollcall_id": rc_id})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._balance(USERS[0]["id"]), 0)
        self.assertEqual([g["rollcall_id"] for g in self.get("/unsettled").json()["games"]], [rc_id])

    async def test_my_dues_names_the_collector(self):
        rc_id = await self._ended_game("Who", "300", USERS[:3])
        dues_svc.set_collector(CHAT_ID, "", False, ADMIN_USER["id"], "Admin",
                               collector_upi="c@ybl", rollcall_id=rc_id, known_identity=USERS[2]["id"])
        await dues_svc.close_game(CHAT_ID, 0, ADMIN_USER["id"], "Admin", target_rollcall_id=rc_id)
        r = self.client.get(f"/api/v1/web/group/{self.gt}/dues/my",
                            headers={"X-Identity-Token": self._tok(USERS[0]["id"])})
        self.assertEqual(r.json()["upi_vpa"], "c@ybl")
        self.assertEqual(r.json()["collector_name"], "User3")


class TestTelegramCollectorPicker(_Base):

    def setUp(self):
        super().setUp()
        _enable_dues(tiers=False)

    async def test_pick_from_the_settle_card(self):
        from handlers.dues import settle_collector_callback
        rc_id = await self._ended_game("Pick", "300", USERS[:3])
        await settle_collector_callback(self.call(f"setcol_l:{rc_id}"))
        datas = _datas(self.last_edited_markup())
        self.assertIn(f"setcol:{rc_id}:{USERS[1]['id']}", datas)
        await settle_collector_callback(self.call(f"setcol:{rc_id}:{USERS[1]['id']}"))
        row = db.get_rollcall(rc_id)
        self.assertEqual((row["collector_uid"], row["collector_name"]), (USERS[1]["id"], "User2"))
        await settle_collector_callback(self.call(f"setcol_paid:{rc_id}"))
        self.assertTrue(db.get_rollcall(rc_id)["collector_paid_ground"])
        await settle_collector_callback(self.call(f"setcol:{rc_id}:{USERS[8]['id']}"))
        self.assertEqual(db.get_rollcall(rc_id)["collector_uid"], USERS[1]["id"], "not IN → refused")


# ── 7–9. hub, who-owes panel, I've paid ────────────────────────────────────

class TestHubPanelSelfPay(_Base):

    def setUp(self):
        super().setUp()
        _enable_dues(tiers=False)

    async def test_hub_and_menu(self):
        from handlers.dues import dues
        get_mock_bot().send_message.reset_mock()
        await dues(self.msg("/dues"))
        datas = _datas(self.last_sent_markup())
        self.assertIn("dueshub:owe", datas)
        self.assertIn("dueshub:settle", datas)
        from commands_registry import COMMANDS
        in_menu = [c["name"] for c in COMMANDS if c["category"] == "Dues & Fund" and c.get("menu", True)]
        self.assertLessEqual(len(in_menu), 13, in_menu)

    async def test_settle_posts_who_owes_and_a_collector_can_mark_paid(self):
        from handlers.dues import settle_confirm_callback
        from handlers.payment_panel import payment_panel_callback, _sessions
        rc_id = await self._ended_game("Owes", "300", USERS[:3])
        dues_svc.set_collector(CHAT_ID, "", False, ADMIN_USER["id"], "Admin",
                               rollcall_id=rc_id, known_identity=USERS[2]["id"])
        get_mock_bot().send_message.reset_mock()
        await settle_confirm_callback(self.call(f"settle_confirm:{rc_id}:0"))
        self.assertTrue(any("Who still owes" in t for t in self.sent_texts()), self.sent_texts())
        (cid, mid), session = next(iter(_sessions.items()))
        row = next(i for i, b in enumerate(session.balances) if b["user_id"] == USERS[0]["id"])

        self.mgr.set_admin_rights(CHAT_ID, True)
        get_mock_bot().get_chat_member.return_value.status = "member"
        await payment_panel_callback(make_call(f"pay_full:{row}:u{USERS[0]['id']}", USERS[2], message_id=mid))
        self.assertEqual(self._balance(USERS[0]["id"]), 0, "the collector marked them paid")
        await payment_panel_callback(make_call(f"pay_full:0:u{USERS[1]['id']}", USERS[5], message_id=mid))
        self.assertEqual(self._balance(USERS[1]["id"]), 100, "a stranger can't")

    async def test_ive_paid_from_the_reminder_dm(self):
        from handlers.dues import self_pay_callback
        rc_id = await self._ended_game("DM", "300", USERS[:3])
        await dues_svc.close_game(CHAT_ID, 0, ADMIN_USER["id"], "Admin", target_rollcall_id=rc_id)
        uid = USERS[0]["id"]
        get_mock_bot().send_message.reset_mock()
        await self_pay_callback(make_call(f"selfpay:{CHAT_ID}:500", USERS[0], chat_id=uid))
        self.assertEqual(self._balance(uid), 0, "capped at what they owed")
        self.assertTrue(any("self-reported" in t for t in self.sent_texts()), "announced in the group")
        db.update_chat_settings(CHAT_ID, dues_self_paid_mode="off")
        await self_pay_callback(make_call(f"selfpay:{CHAT_ID}:100", USERS[1], chat_id=USERS[1]["id"]))
        self.assertEqual(self._balance(USERS[1]["id"]), 100, "off → refused")


# ── Review fixes (same day) ────────────────────────────────────────────────

class TestReviewFixes(_WebBase):

    async def _settled(self, title="R", fee="300", players=None):
        rc_id = await self._ended_game(title, fee, players or USERS[:3])
        await dues_svc.close_game(CHAT_ID, 0, ADMIN_USER["id"], "Admin", target_rollcall_id=rc_id)
        return rc_id

    async def test_a_web_body_name_never_renames_a_member(self):
        await self._settled()
        uid = USERS[0]["id"]
        self.post("/waive", {"member_name": "zzz stray", "user_id": uid, "amount": 10})
        names = {b["user_id"]: b["member_name"] for b in db.get_all_dues_balances(CHAT_ID)}
        self.assertEqual(names[uid], "User1")

    async def test_a_forged_settle_button_cannot_settle_an_open_rollcall(self):
        from handlers.dues import settle_confirm_callback
        await self._ended_game("Done", "300", USERS[:3])
        rc = await self.start_rc("Still open")
        rc.event_fee = "300"
        rc.save()
        await self.vote_in(USERS[5])
        await settle_confirm_callback(self.call(f"settle_confirm:{rc.id}:0"))
        self.assertIsNone(db.get_game_closure(rc.id))
        self.assertIsNotNone(self.rc(0))

    async def test_empty_game_close_refuses_a_game_with_players(self):
        from handlers.dues import settle_empty_callback
        rc_id = await self._ended_game("Had players", "300", USERS[:3])
        await settle_empty_callback(self.call(f"settle_empty:{rc_id}"))
        self.assertIsNone(db.get_game_closure(rc_id), "players were IN — not closed at zero")

    async def test_web_dismisses_a_game_nobody_played(self):
        rc_id = await self._ended_game("Nobody", "300", [])
        self.assertEqual(self.get(f"/game/{rc_id}").json()["in_count"], 0)
        r = self.post(f"/game/{rc_id}/dismiss", {})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNotNone(db.get_game_closure(rc_id))
        played = await self._ended_game("Played", "300", USERS[:2])
        self.assertEqual(self.post(f"/game/{played}/dismiss", {}).status_code, 409)

    async def test_a_game_before_the_season_cannot_be_settled_by_id(self):
        rc_id = await self._ended_game("Old season", "300", USERS[:3])
        with db._cursor(commit=True) as cur:
            ph = "%s" if db.db_type == "postgresql" else "?"
            cur.execute(f"UPDATE rollcalls SET ended_at = {ph} WHERE id = {ph}", ("2000-01-01 00:00:00", rc_id))
        dues_svc.stamp_dues_epoch(CHAT_ID)
        self.assertTrue(db.rollcall_predates_dues_epoch(CHAT_ID, rc_id))
        r = self.post("/close-game", {"rollcall_id": rc_id, "subsidy": 0})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertIsNone(db.get_game_closure(rc_id))

    async def test_qr_pays_the_same_person_the_card_names(self):
        rc_id = await self._ended_game("QR", "300", USERS[:3])
        dues_svc.set_collector(CHAT_ID, "", False, ADMIN_USER["id"], "Admin",
                               collector_upi="coll@okaxis", rollcall_id=rc_id, known_identity=USERS[2]["id"])
        await dues_svc.close_game(CHAT_ID, 0, ADMIN_USER["id"], "Admin", target_rollcall_id=rc_id)
        from api.identity import issue_scoped_token
        from api.routes.dues import _qr_scope
        tok = issue_scoped_token(USERS[0]["id"], _qr_scope(CHAT_ID), ttl_seconds=60)
        seen = []
        import io
        with patch("utils.card_gen.qr_png", side_effect=lambda vpa, amt: seen.append(vpa) or io.BytesIO(b"png")):
            r = self.client.get(f"/api/v1/web/group/{self.gt}/dues/qr", params={"id_token": tok, "amount": 100})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(seen, ["coll@okaxis"])

    async def test_settle_card_pick_reuses_the_collectors_upi(self):
        from handlers.dues import settle_collector_callback
        first = await self._ended_game("First", "300", USERS[:3])
        dues_svc.set_collector(CHAT_ID, "", False, ADMIN_USER["id"], "Admin",
                               collector_upi="u2@okaxis", rollcall_id=first, known_identity=USERS[1]["id"])
        await dues_svc.close_game(CHAT_ID, 0, ADMIN_USER["id"], "Admin", target_rollcall_id=first)
        second = await self._ended_game("Second", "300", USERS[:3])
        await settle_collector_callback(self.call(f"setcol:{second}:{USERS[1]['id']}"))
        self.assertEqual(db.get_rollcall(second)["collector_upi"], "u2@okaxis")


class TestSelfPayForged(_Base):

    async def test_a_made_up_group_id_creates_nothing(self):
        from handlers.dues import self_pay_callback
        fake = -100_999_777
        await self_pay_callback(make_call(f"selfpay:{fake}:100", USERS[0], chat_id=USERS[0]["id"]))
        self.assertEqual(db.get_dues_balance(fake, user_id=USERS[0]["id"]), 0)
        with db._cursor() as cur:
            ph = "%s" if db.db_type == "postgresql" else "?"
            cur.execute(f"SELECT 1 FROM chats WHERE chat_id = {ph}", (fake,))
            self.assertIsNone(cur.fetchone(), "no chat row for a forged id")


class TestSeasonBoundary(_WebBase):

    async def test_a_game_ending_the_second_the_season_starts_can_be_settled(self):
        """CI load test, 2026-12-15: /enable_dues and the game's end in the same
        second — the strict `ended_at > epoch` made the game pre-season, and
        Settle now failed in every group."""
        rc_id = await self._ended_game("Same second", "300", USERS[:3])
        ended = str(db.get_rollcall(rc_id)["ended_at"])[:19]
        db.update_chat_settings(CHAT_ID, dues_epoch=ended)
        self.assertFalse(db.rollcall_predates_dues_epoch(CHAT_ID, rc_id))
        self.assertIn(rc_id, [g["rollcall_id"] for g in self.get("/unsettled").json()["games"]])
        r = self.post("/close-game", {"rollcall_id": rc_id, "subsidy": 0})
        self.assertEqual(r.status_code, 200, r.text)
