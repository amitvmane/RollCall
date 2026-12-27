"""Everything shown on the web page and in Telegram stays in sync (owner,
2026-12-16: "All data presentation in both app and telegram should be in
sync (ALL)").

  * services/sync.chat_rev fingerprints everything a group's pages show; the
    web page redraws on a change (its 20 s poll) — every table is classified
    as shown or not, so a new one can't fall out of the sync;
  * live_sync keeps Telegram's live messages — panel, "Who still owes",
    penalty panel, no-show review prompts — in step with changes from any
    surface, editing only what changed.
"""
import unittest

import db
from helpers import IntegrationBase, CHAT_ID, ADMIN_USER, USERS, make_call
from mock_helpers import get_mock_bot
from services import dues as dues_svc
from services import ghost as ghost_svc
from services import sync as sync_svc

A, B, C = USERS[:3]


def _enable_dues(tiers=True):
    db.get_or_create_chat(CHAT_ID)
    db.update_chat_settings(CHAT_ID, dues_enabled=1, dues_round_step=10, upi_vpa="group@upi")
    if tiers:
        dues_svc.seed_default_penalty_tiers(CHAT_ID)


def _edits_to(mid):
    out = []
    for args, kw in get_mock_bot().edit_message_text.call_args_list:
        target = args[2] if len(args) > 2 else kw.get("message_id")
        if target == mid:
            out.append(str(args[0] if args else kw.get("text", "")))
    return out


class _Base(IntegrationBase):

    async def _game(self, title, players, fee="300", end=True):
        rc = await self.start_rc(title)
        rc.event_fee = fee
        rc.save()
        for u in players:
            await self.vote_in(u)
        rc_id = rc.id
        if end:
            await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        return rc_id

    async def sync(self):
        import live_sync
        await live_sync.sync_chat(CHAT_ID)


class TestEveryTableIsClassified(IntegrationBase):

    def test_schema_tables_are_shown_or_explained(self):
        with db._cursor() as cur:
            if db.db_type == "postgresql":
                cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            else:
                cur.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            tables = {r[0] for r in cur.fetchall()}
        tables.discard("sqlite_sequence")
        unclassified = tables - set(sync_svc.SHOWN) - set(sync_svc.NOT_SHOWN)
        self.assertEqual(unclassified, set(),
                         "a new table: add it to services/sync.SHOWN (the pages show it) "
                         "or NOT_SHOWN (with why)")
        self.assertEqual(set(sync_svc.SHOWN) & set(sync_svc.NOT_SHOWN), set())

    def test_every_shown_query_runs(self):
        part = sync_svc._db_part(CHAT_ID)
        self.assertEqual([t for t, rows in part if rows == "?"], [])

    def test_same_data_same_fingerprint(self):
        # Row objects printed by address once made every pass a "change".
        db.get_or_create_chat(CHAT_ID)
        self.assertEqual(repr(sync_svc._db_part(CHAT_ID)), repr(sync_svc._db_part(CHAT_ID)))


class TestFingerprintFollowsEverything(_Base):

    def rev(self):
        return sync_svc.chat_rev(CHAT_ID)

    async def test_moves_with_what_people_see_and_not_with_noise(self):
        _enable_dues()
        rc_id = await self._game("Sat", [A, B])
        seen = [self.rev()]

        def changed(what):
            self.assertNotEqual(self.rev(), seen[-1], what)
            seen.append(self.rev())

        def same(what):
            self.assertEqual(self.rev(), seen[-1], what)

        await dues_svc.close_game(CHAT_ID, 0, ADMIN_USER["id"], "Admin", target_rollcall_id=rc_id)
        changed("a game settled (balances, closures)")
        dues_svc.mark_paid(CHAT_ID, A["first_name"], ADMIN_USER["id"], "Admin",
                           amount=None, is_admin=True, known_identity=A["id"])
        changed("a payment")
        db.update_chat_settings(CHAT_ID, shh_mode=1)
        changed("a setting")
        db.upsert_penalty_tier(CHAT_ID, "very_late", 300, "30+ min", 30, False)
        changed("a penalty tier")
        db.create_or_update_template(CHAT_ID, "sunday", title="Sunday game")
        changed("a template")
        db.set_web_admin(CHAT_ID, C["id"], C["first_name"])
        changed("an admin granted")
        ghost_svc.review_session(CHAT_ID, rc_id, {B["id"]})
        changed("a no-show review")
        db.increment_group_view_count(db.get_or_create_chat(CHAT_ID)["group_web_token"] or "tok")
        same("someone opened the page")
        await self.start_rc("Next")
        changed("a rollcall opened")
        db.update_rollcall(self.rc().id, reminder_before_close_sent=1)
        same("a reminder's sent-stamp")


class TestWhoStillOwesFollowsTheLedger(_Base):

    async def test_a_payment_marked_elsewhere_redraws_the_list(self):
        from handlers.payment_panel import send_payment_panel, _sessions
        _enable_dues(tiers=False)
        rc_id = await self._game("Owes", [A, B, C])
        await dues_svc.close_game(CHAT_ID, 0, ADMIN_USER["id"], "Admin", target_rollcall_id=rc_id)
        _sessions.clear()
        await send_payment_panel(CHAT_ID)
        (cid, mid), session = next(iter(_sessions.items()))
        self.assertIn(A["id"], [b["user_id"] for b in session.balances])
        await self.sync()                                  # first look
        get_mock_bot().edit_message_text.reset_mock()
        await self.sync()
        self.assertEqual(_edits_to(mid), [], "nothing changed, nothing edited")

        dues_svc.mark_paid(CHAT_ID, A["first_name"], ADMIN_USER["id"], "Admin",   # the web card
                           amount=None, is_admin=True, known_identity=A["id"])
        await self.sync()
        self.assertEqual(len(_edits_to(mid)), 1)
        self.assertNotIn(A["id"], [b["user_id"] for b in session.balances])

    async def test_a_panel_open_on_one_person_is_left_alone(self):
        from handlers.payment_panel import send_payment_panel, payment_panel_callback, _sessions
        _enable_dues(tiers=False)
        rc_id = await self._game("Owes", [A, B])
        await dues_svc.close_game(CHAT_ID, 0, ADMIN_USER["id"], "Admin", target_rollcall_id=rc_id)
        _sessions.clear()
        await send_payment_panel(CHAT_ID)
        (cid, mid), session = next(iter(_sessions.items()))
        await self.sync()
        row = next(i for i, b in enumerate(session.balances) if b["user_id"] == B["id"])
        await payment_panel_callback(make_call(f"pay_pick:{row}:u{B['id']}", ADMIN_USER, message_id=mid))
        get_mock_bot().edit_message_text.reset_mock()
        dues_svc.mark_paid(CHAT_ID, A["first_name"], ADMIN_USER["id"], "Admin",
                           amount=None, is_admin=True, known_identity=A["id"])
        await self.sync()
        self.assertEqual(_edits_to(mid), [], "an admin is looking at B — don't swap the screen")


class TestPenaltyPanelFollowsTheLedger(_Base):

    def setUp(self):
        super().setUp()
        _enable_dues()

    async def _game(self, title, players, fee="300", end=True):
        rc_id = await super()._game(title, players, fee, end)
        from handlers.dues import settle_now_callback
        await settle_now_callback(self.call(f"settle_now:{rc_id}", ADMIN_USER, message_id=4242))
        return rc_id

    def _panel(self):
        from handlers.penalty_panel import _sessions
        return next((k, s) for k, s in _sessions.items() if k[0] == CHAT_ID)

    async def test_a_penalty_charged_on_the_web_shows_and_locks_the_player(self):
        from handlers.penalty_panel import penalty_panel_callback
        rc_id = await self._game("Pen", [A, B])
        (cid, mid), session = self._panel()
        await self.sync()
        a = next(m for m in session.members if m["user_id"] == A["id"])
        dues_svc.charge_tier(CHAT_ID, rc_id, "late_short", [a], ADMIN_USER["id"], "Admin")   # web card
        await self.sync()
        self.assertTrue(any("late" in t and f": {A['first_name']}" in t.split("\n\n")[-1] and "\n\n" in t for t in _edits_to(mid)), _edits_to(mid))
        # They are shown with it, so nobody charges them again by mistake.
        await penalty_panel_callback(make_call(f"pen_t:{rc_id}:ditch", ADMIN_USER, message_id=mid))
        labels = [b.text for b in self.last_edited_markup().keyboard]
        self.assertTrue(any(l.startswith("🟡₹") and A["first_name"] in l for l in labels), labels)

    async def test_settled_elsewhere_closes_the_panel(self):
        from handlers.penalty_panel import _sessions
        rc_id = await self._game("Pen", [A, B])
        (cid, mid), _ = self._panel()
        await self.sync()
        await dues_svc.close_game(CHAT_ID, 0, ADMIN_USER["id"], "Admin", target_rollcall_id=rc_id)
        await self.sync()
        self.assertTrue(any("settled" in t for t in _edits_to(mid)), _edits_to(mid))
        self.assertNotIn((cid, mid), _sessions)

    async def test_done_after_a_web_review_does_not_forgive_twice(self):
        self.mgr.set_ghost_tracking_enabled(CHAT_ID, True)
        self.mgr.set_absent_limit(CHAT_ID, 10)     # 2 no-shows mustn't block A's vote
        for _ in range(2):
            db.increment_ghost_count(CHAT_ID, A["id"], A["first_name"])
        rc_id = await self._game("Pen", [A, B])
        ghost_svc.review_session(CHAT_ID, rc_id, set())      # web: everyone came → A forgiven once
        self.assertEqual(db.get_ghost_count(CHAT_ID, A["id"]), 1)
        await self.tap_penalty_done()
        self.assertEqual(db.get_ghost_count(CHAT_ID, A["id"]), 1, "Done must not forgive again")


class TestReviewPromptsClose(_Base):

    def setUp(self):
        super().setUp()
        self.mgr.set_ghost_tracking_enabled(CHAT_ID, True)

    def _prompt_mid(self):
        from handlers.ghost import _review_msgs
        return next(iter(next(v for k, v in _review_msgs.items() if k[0] == CHAT_ID)))

    async def test_a_review_done_on_the_web_closes_the_telegram_prompt(self):
        from handlers.ghost import REVIEW_CLOSED_TEXT
        rc_id = await self._game("Rev", [A, B], fee=None)
        mid = self._prompt_mid()
        await self.sync()
        ghost_svc.review_session(CHAT_ID, rc_id, {B["id"]})
        await self.sync()
        self.assertEqual(_edits_to(mid), [REVIEW_CLOSED_TEXT])

    async def test_a_prompt_that_finished_the_review_keeps_its_own_summary(self):
        from handlers.ghost import REVIEW_CLOSED_TEXT, ghost_callback_handler
        rc_id = await self._game("Rev", [A, B], fee=None)
        mid = self._prompt_mid()
        await self.sync()
        await ghost_callback_handler(make_call(f"ghost_no_{rc_id}", ADMIN_USER, message_id=mid))
        await self.sync()
        self.assertNotIn(REVIEW_CLOSED_TEXT, _edits_to(mid))
        self.assertTrue(any("Everyone on time" in t for t in _edits_to(mid)))


class TestPanelFollowsTheRollcall(_Base):

    async def test_a_change_without_a_redraw_is_drawn(self):
        await self.start_rc("Panel")
        await self.vote_in(A)
        mid = self.bs._panel_msg_ids[(CHAT_ID, 1)]
        await self.sync()
        get_mock_bot().edit_message_text.reset_mock()
        await self.sync()
        self.assertEqual(_edits_to(mid), [], "unchanged: not edited")
        from services import voting as voting_svc        # a service call that doesn't redraw
        await voting_svc.vote_in(CHAT_ID, B["id"], B["first_name"], B.get("username"))
        await self.sync()
        self.assertEqual(len(_edits_to(mid)), 1)
        self.assertIn(B["first_name"], _edits_to(mid)[0])


if __name__ == "__main__":
    unittest.main()
