"""
Settle parity, pre-deploy review (2026-12-15), against a real database:

  1. A web settle does what a Telegram settle does after it: "Who still
     owes", the settle reminder unpinned, the QR/receipt — one implementation
     (handlers.dues._finish_settle_dues). The web dismiss unpins too.
  2. The no-show penalty charged on the web records the no-show, as the
     Telegram penalty panel does (while the review is open). The review —
     either surface — then shows them ticked, never forgives them and never
     counts them twice (services.ghost.recorded).
  3. A penalty is filed under its game (dues entry and fund row).
  4. A no-show is never also late, whichever order the marks come in.
"""
from services import ghost as ghost_svc
from services import late_arrivals as late_svc
import db
from helpers import CHAT_ID, ADMIN_USER, USERS
from mock_helpers import get_mock_bot
from test_dues_flow_2026_12_15 import _WebBase

A, B, C = USERS[0], USERS[1], USERS[2]


def _ghost_events(rc_id, uid):
    with db._cursor() as cur:
        cur.execute(f"SELECT COUNT(*) FROM ghost_events WHERE rollcall_id = {db.ph()} AND user_id = {db.ph()}",
                    (rc_id, uid))
        row = cur.fetchone()
    return list(row.values())[0] if isinstance(row, dict) else row[0]


class TestWebSettleFollowUp(_WebBase):

    async def test_web_settle_posts_who_owes_and_unpins_the_reminder(self):
        from handlers import dues as dues_h
        rc_id = await self._ended_game("Owes", "300", USERS[:3])
        await dues_h.send_settle_nudge(CHAT_ID, rc_id, "Owes")
        self.assertIn((CHAT_ID, rc_id), dues_h._settle_nudge_msgs)
        bot = get_mock_bot()
        bot.send_message.reset_mock()
        bot.unpin_chat_message.reset_mock()

        r = self.post("/close-game", {"rollcall_id": rc_id, "subsidy": 0})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(any("Who still owes" in t for t in self.sent_texts()), self.sent_texts())
        self.assertNotIn((CHAT_ID, rc_id), dues_h._settle_nudge_msgs)
        self.assertEqual(bot.unpin_chat_message.call_count, 1)

    async def test_web_dismiss_unpins_the_reminder(self):
        from handlers import dues as dues_h
        rc = await self.start_rc("Nobody came")
        rc_id = rc.id
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        await dues_h.send_settle_nudge(CHAT_ID, rc_id, "Nobody came")
        r = self.post(f"/game/{rc_id}/dismiss", {})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn((CHAT_ID, rc_id), dues_h._settle_nudge_msgs)


class TestWebNoShowPenalty(_WebBase):

    async def _game(self):
        await self.toggle_ghost_tracking(self.msg("/toggle_ghost_tracking on", ADMIN_USER))
        return await self._ended_game("Sunday", "300", [A, B, C])

    def _ditch(self, rc_id):
        tiers = self.get(f"/game/{rc_id}").json()["tiers"]
        return next(t for t in tiers if t["is_ditch"])

    def _review(self, rc_id, ghosts=(), late=()):
        return self.client.post(
            f"/api/v1/web/group/{self.gt}/ghost/review",
            json={"id_token": self._tok(), "rollcall_id": rc_id,
                  "ghost_user_ids": list(ghosts), "late_user_ids": list(late)})

    async def test_records_the_no_show_and_the_review_keeps_it(self):
        rc_id = await self._game()
        late_svc.set_late(CHAT_ID, rc_id, user_id=C["id"], late=True, marked_by=ADMIN_USER["id"])
        r = self.post(f"/game/{rc_id}/penalty", {"tier_name": self._ditch(rc_id)["name"], "user_id": C["id"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["no_show_recorded"])
        self.assertIn("recorded as a no-show", r.json()["announcement"])
        self.assertEqual(ghost_svc.recorded(rc_id), {C["id"]})
        self.assertNotIn(f"u{C['id']}", late_svc.late_keys(rc_id), "a no-show is never also late")

        sessions = self.client.get(f"/api/v1/web/group/{self.gt}/ghost/sessions",
                                   headers={"X-Identity-Token": self._tok()}).json()["sessions"]
        cands = {c["user_id"]: c["recorded"] for c in sessions[0]["candidates"]}
        self.assertEqual(cands[C["id"]], True)
        self.assertEqual(cands[A["id"]], False)

        # The admin saves the review without ticking them (or ticking them):
        # still one no-show, never forgiven, never counted twice; late refused.
        r = self._review(rc_id, late=[C["id"]])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["ghosts"], 1)
        self.assertEqual(db.get_ghost_count(CHAT_ID, C["id"]), 1)
        self.assertEqual(_ghost_events(rc_id, C["id"]), 1)
        self.assertNotIn(f"u{C['id']}", late_svc.late_keys(rc_id))

    async def test_ticking_them_again_in_the_review_counts_once(self):
        rc_id = await self._game()
        self.post(f"/game/{rc_id}/penalty", {"tier_name": self._ditch(rc_id)["name"], "user_id": C["id"]})
        r = self._review(rc_id, ghosts=[C["id"]])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(db.get_ghost_count(CHAT_ID, C["id"]), 1)
        self.assertEqual(_ghost_events(rc_id, C["id"]), 1)

    async def test_after_the_review_the_penalty_is_money_only(self):
        rc_id = await self._game()
        self._review(rc_id)
        r = self.post(f"/game/{rc_id}/penalty", {"tier_name": self._ditch(rc_id)["name"], "user_id": C["id"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["no_show_recorded"])
        self.assertEqual(ghost_svc.recorded(rc_id), set())

    async def test_late_tier_on_a_recorded_no_show_is_not_a_late_arrival(self):
        rc_id = await self._game()
        tiers = self.get(f"/game/{rc_id}").json()["tiers"]
        self.post(f"/game/{rc_id}/penalty", {"tier_name": self._ditch(rc_id)["name"], "user_id": C["id"]})
        late = next(t for t in tiers if t["late"])
        self.post(f"/game/{rc_id}/penalty", {"tier_name": late["name"], "user_id": C["id"]})
        self.assertNotIn(f"u{C['id']}", late_svc.late_keys(rc_id))

    async def test_penalties_are_filed_under_their_game(self):
        rc_id = await self._game()
        self.post(f"/game/{rc_id}/penalty", {"tier_name": self._ditch(rc_id)["name"], "user_id": C["id"]})
        pens = [e for e in db.get_dues_entries_for_rollcall(rc_id) if e["entry_type"] == "penalty"]
        self.assertEqual(len(pens), 1)
        fund = [t for t in db.get_fund_transactions_for_rollcall(rc_id) if t["txn_type"] == "penalty"]
        self.assertEqual(len(fund), 1)


class TestTelegramReviewKeepsRecorded(_WebBase):

    async def test_shown_ticked_and_cannot_be_toggled(self):
        from bot_state import _build_ghost_select_keyboard
        from handlers.ghost import ghost_callback_handler
        await self.toggle_ghost_tracking(self.msg("/toggle_ghost_tracking on", ADMIN_USER))
        rc_id = await self._ended_game("Sunday", "300", [A, B, C])
        tiers = self.get(f"/game/{rc_id}").json()["tiers"]
        ditch = next(t for t in tiers if t["is_ditch"])
        self.post(f"/game/{rc_id}/penalty", {"tier_name": ditch["name"], "user_id": C["id"]})

        kb = _build_ghost_select_keyboard(rc_id, db.get_rollcall_in_users(rc_id), set())
        labels = {b.callback_data: b.text for b in kb.keyboard}
        self.assertEqual(labels[f"ghost_tog_{rc_id}_{C['id']}"], "👻 ✓")

        bot = get_mock_bot()
        bot.answer_callback_query.reset_mock()
        await ghost_callback_handler(self.call(f"ghost_tog_{rc_id}_{C['id']}"))
        self.assertIn("Already recorded as a no-show", str(bot.answer_callback_query.call_args))
        await ghost_callback_handler(self.call(f"ghost_late_{rc_id}_{C['id']}"))
        self.assertNotIn(f"u{C['id']}", late_svc.late_keys(rc_id))

        # Done with nothing ticked: they stay a no-show, A and B are forgiven.
        bot.edit_message_text.reset_mock()
        await ghost_callback_handler(self.call(f"ghost_done_{rc_id}"))
        self.assertEqual(db.get_ghost_count(CHAT_ID, C["id"]), 1)
        self.assertEqual(_ghost_events(rc_id, C["id"]), 1)
        self.assertIn("already recorded with the no-show penalty", str(bot.edit_message_text.call_args))
