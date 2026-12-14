"""
Late arrivals: the post-game review marks each IN player ✅ on time (the
default), ⏰ late or 👻 a no-show. One record per player per game, read by
/stats and the reviews; an opt-in tag post after Done (off by default, never
before Done). In dues groups the penalty panel's late tiers write the same
record. Real handlers, real SQLite, mocked Telegram.
"""
import db
from helpers import IntegrationBase, ADMIN_USER, CHAT_ID, USERS
from mock_helpers import get_mock_bot
from services import late_arrivals as late_svc, stats as stats_svc

A, B, C = USERS[0], USERS[1], USERS[2]


def _last_rc_id():
    with db._cursor() as cur:
        cur.execute(f"SELECT MAX(id) FROM rollcalls WHERE chat_id = {db.ph()}", (CHAT_ID,))
        row = cur.fetchone()
    return list(row.values())[0] if isinstance(row, dict) else row[0]


class _Review(IntegrationBase):

    async def _game(self, guests=()):
        await self.toggle_ghost_tracking(self.msg("/toggle_ghost_tracking on", ADMIN_USER))
        await self.start_rc("Sunday")
        for u in (A, B, C):
            await self.vote_in(u)
        for g in guests:
            await self.set_in_for(self.msg(f"/sif {g}", ADMIN_USER))
        await self.end_roll_call(self.msg("/erc", ADMIN_USER))
        self.rc_id = _last_rc_id()

    async def _tap(self, data, user=ADMIN_USER):
        from handlers.ghost import ghost_callback_handler
        await ghost_callback_handler(self.call(data, user))

    def _buttons(self):
        """Labels → callback data of the last edited/sent keyboard."""
        bot = get_mock_bot()
        for mock in (bot.edit_message_reply_markup, bot.edit_message_text, bot.send_message):
            for call in reversed(mock.call_args_list):
                kb = call.kwargs.get("reply_markup")
                if kb is not None:
                    # The test telebot keeps buttons flat (no rows).
                    return {b.text: b.callback_data for b in kb.keyboard}
        return {}

    def _tag_posts(self):
        return [t for t in self.sent_texts() if t.startswith("📋 After")]


class TestReviewPanel(_Review):

    async def test_prompt_and_a_late_button_beside_each_player(self):
        await self._game()
        self.assertTrue(any("Anyone late or a no-show for 'Sunday'" in t for t in self.sent_texts()))
        await self._tap(f"ghost_yes_{self.rc_id}")
        b = self._buttons()
        self.assertEqual(b[A["first_name"]], f"ghost_tog_{self.rc_id}_{A['id']}")
        kb = get_mock_bot().edit_message_text.call_args.kwargs["reply_markup"]
        self.assertEqual([x.callback_data for x in kb.keyboard if x.text == "⏰"],
                         [f"ghost_late_{self.rc_id}_{u['id']}" for u in (A, B, C)])

    async def test_late_and_no_show_exclude_each_other(self):
        await self._game()
        await self._tap(f"ghost_yes_{self.rc_id}")
        await self._tap(f"ghost_late_{self.rc_id}_{A['id']}")
        self.assertEqual(late_svc.late_keys(self.rc_id), {f"u{A['id']}"})
        self.assertIn("⏰ late ✓", self._buttons())
        await self._tap(f"ghost_tog_{self.rc_id}_{A['id']}")          # now a no-show
        self.assertEqual(late_svc.late_keys(self.rc_id), set())
        await self._tap(f"ghost_late_{self.rc_id}_{A['id']}")         # late again
        self.assertEqual(late_svc.late_keys(self.rc_id), {f"u{A['id']}"})
        await self._tap(f"ghost_done_{self.rc_id}")
        self.assertEqual(db.get_ghost_count(CHAT_ID, A["id"]), 0, "late, not a no-show")

    async def test_done_summarises_and_stats_count_it(self):
        await self._game()
        await self._tap(f"ghost_yes_{self.rc_id}")
        await self._tap(f"ghost_late_{self.rc_id}_{B['id']}")
        await self._tap(f"ghost_done_{self.rc_id}")
        edited = [str(c.args[0]) for c in get_mock_bot().edit_message_text.call_args_list]
        self.assertTrue(any(f"⏰ Late: {B['first_name']}" in t for t in edited), edited)
        self.assertEqual(stats_svc.personal_stats(CHAT_ID, B["id"])["late_arrivals"], 1)
        self.assertEqual(stats_svc.personal_stats(CHAT_ID, A["id"])["late_arrivals"], 0)

    async def test_no_tag_post_unless_the_group_opted_in(self):
        await self._game()
        await self._tap(f"ghost_yes_{self.rc_id}")
        await self._tap(f"ghost_late_{self.rc_id}_{B['id']}")
        await self._tap(f"ghost_done_{self.rc_id}")
        self.assertEqual(self._tag_posts(), [])

    async def test_tags_late_and_no_shows_only_after_done(self):
        from handlers.ghost import late_tags_cmd
        await late_tags_cmd(self.msg("/late_tags on", ADMIN_USER))
        db.upsert_chat_member(CHAT_ID, ADMIN_USER["id"], ADMIN_USER["first_name"], ADMIN_USER["username"])
        await self._game(guests=["Kiran"])
        await self._tap(f"ghost_yes_{self.rc_id}")
        await self._tap(f"ghost_late_{self.rc_id}_{B['id']}")
        from utils.text import callback_key
        await self._tap(f"ghost_latep_{self.rc_id}_{callback_key('Kiran')}")
        await self._tap(f"ghost_tog_{self.rc_id}_{C['id']}")
        self.assertEqual(self._tag_posts(), [], "nothing before Done")
        await self._tap(f"ghost_done_{self.rc_id}")
        posts = self._tag_posts()
        self.assertEqual(len(posts), 1)
        post = posts[0]
        self.assertIn(f"@{B['username']}", post)
        self.assertIn(f"Kiran (added by @{ADMIN_USER['username']})", post)
        self.assertIn(f"👻 No-show: @{C['username']}", post)
        self.assertNotIn(A["username"], post, "on time is never tagged")
        sent = [c for c in get_mock_bot().send_message.call_args_list if str(c.args[1]).startswith("📋 After")]
        self.assertEqual(sent[0].kwargs.get("parse_mode"), "HTML")

    async def test_only_admins_mark(self):
        await self._game()
        self.mgr.set_admin_rights(CHAT_ID, True)
        get_mock_bot().get_chat_member.return_value.status = "member"
        await self._tap(f"ghost_late_{self.rc_id}_{B['id']}", user=A)
        self.assertEqual(late_svc.late_keys(self.rc_id), set())

    async def test_someone_not_in_the_game_cant_be_marked(self):
        await self._game()
        await self._tap(f"ghost_late_{self.rc_id}_999999")
        self.assertEqual(late_svc.late_keys(self.rc_id), set())


class TestDuesLateTier(_Review):
    """A dues group marks lateness with the penalty panel's time-based late
    tiers — that writes the same late-arrival record (one mark, not two)."""

    async def test_late_tier_records_a_late_arrival(self):
        db.update_chat_settings(CHAT_ID, dues_enabled=1, upi_vpa="club@upi")
        from services import dues as dues_svc
        dues_svc.seed_default_penalty_tiers(CHAT_ID)
        await self._game()
        from handlers.penalty_panel import send_penalty_panel, _sessions
        await send_penalty_panel(CHAT_ID, self.rc_id, "Sunday", ghost_eligible=True)
        (cid, mid), session = next(iter(_sessions.items()))
        idx = next(i for i, m in enumerate(session.members) if m["_identity"] == B["id"])
        from utils.text import callback_key
        for data in (f"pen_t:{self.rc_id}:{callback_key('late_short')}", f"pen_g:{self.rc_id}:{idx}",
                     f"pen_a:{self.rc_id}"):
            await self.penalty_panel_callback(self.call(data, ADMIN_USER, message_id=mid))
        self.assertEqual(late_svc.late_keys(self.rc_id), {f"u{B['id']}"})
        self.assertEqual(stats_svc.personal_stats(CHAT_ID, B["id"])["late_arrivals"], 1)


class TestWebReview(_Review):
    """The web page's no-show review marks late too (Telegram parity)."""

    async def test_web_review_records_late_and_refuses_bad_marks(self):
        import os
        from unittest.mock import patch
        from fastapi.testclient import TestClient
        from api.main import app
        from api.identity import issue_identity_token
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"}))
        await self._game()
        db.set_web_admin(CHAT_ID, ADMIN_USER["id"], "Admin")
        token = db.get_or_create_chat(CHAT_ID).get("group_web_token")
        if not token:
            from services.web import get_group_web_token
            token = get_group_web_token(CHAT_ID)
        res = TestClient(app).post(f"/api/v1/web/group/{token}/ghost/review", json={
            "id_token": issue_identity_token(ADMIN_USER["id"]), "rollcall_id": self.rc_id,
            "ghost_user_ids": [C["id"]],
            "late_user_ids": [A["id"], C["id"], 424242],       # C is a no-show; 424242 not in the game
        })
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["late"], 1)
        self.assertEqual(late_svc.late_keys(self.rc_id), {f"u{A['id']}"})
        self.assertEqual(stats_svc.personal_stats(CHAT_ID, A["id"])["late_arrivals"], 1)
