"""
Late arrivals: the post-game review marks each IN player ✅ on time (the
default), ⏰ late or 👻 a no-show. One record per player per game, read by
/stats and the reviews; an tag post after Done (on unless an admin switches it
off; never before Done). In dues groups the penalty panel's late tiers write the same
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

    def setUp(self):
        super().setUp()
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        bot = get_mock_bot()
        bot.send_animation = AsyncMock(return_value=SimpleNamespace(message_id=777))
        bot.edit_message_caption = AsyncMock()

    async def _game(self, guests=()):
        await self.toggle_ghost_tracking(self.msg("/toggle_ghost_tracking on", ADMIN_USER))
        await self.start_rc("Sunday")
        for u in (A, B, C):
            await self.vote_in(u)
        for g in guests:
            await self.set_in_for(self.msg(f"/sif {g}", ADMIN_USER))
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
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
        """The tag post: a GIF's caption when someone was late, else text."""
        bot = get_mock_bot()
        caps = [str(c.kwargs.get("caption", "")) for c in bot.send_animation.call_args_list]
        return [t for t in self.sent_texts() + caps if t.startswith("📋 After")]


class TestReviewPanel(_Review):

    async def test_prompt_and_a_late_button_beside_each_player(self):
        await self._game()
        self.assertTrue(any("Anyone late or a no-show for 'Sunday'" in t for t in self.sent_texts()))
        await self._tap(f"ghost_yes_{self.rc_id}")
        kb = get_mock_bot().edit_message_text.call_args.kwargs["reply_markup"]
        rows = [(kb.keyboard[i].text, kb.keyboard[i + 1].callback_data, kb.keyboard[i + 2].callback_data)
                for i in range(0, 9, 3)]
        # Each row: [name] [👻] [⏰] — both marks in front of the name.
        self.assertEqual(rows, [(u["first_name"], f"ghost_tog_{self.rc_id}_{u['id']}",
                                 f"ghost_late_{self.rc_id}_{u['id']}") for u in (A, B, C)])
        self.assertEqual(kb.keyboard[0].callback_data, f"ghost_info_{self.rc_id}")

    async def test_late_and_no_show_exclude_each_other(self):
        await self._game()
        await self._tap(f"ghost_yes_{self.rc_id}")
        await self._tap(f"ghost_late_{self.rc_id}_{A['id']}")
        self.assertEqual(late_svc.late_keys(self.rc_id), {f"u{A['id']}"})
        b = self._buttons()
        self.assertIn("⏰ ✓", b)
        self.assertIn(f"⏰ {A['first_name']}", b, "the name shows the mark")
        await self._tap(f"ghost_tog_{self.rc_id}_{A['id']}")          # now a no-show
        self.assertEqual(late_svc.late_keys(self.rc_id), set())
        b = self._buttons()
        self.assertIn("👻 ✓", b)
        self.assertNotIn("⏰ ✓", b, "only one of the two")
        await self._tap(f"ghost_info_{self.rc_id}")                    # the name: only a hint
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

    async def test_tags_post_by_default(self):
        db.upsert_chat_member(CHAT_ID, ADMIN_USER["id"], ADMIN_USER["first_name"], ADMIN_USER["username"])
        await self._game()
        await self._tap(f"ghost_yes_{self.rc_id}")
        await self._tap(f"ghost_late_{self.rc_id}_{B['id']}")
        await self._tap(f"ghost_done_{self.rc_id}")
        self.assertEqual(len(self._tag_posts()), 1)

    async def test_no_tag_post_when_switched_off(self):
        from handlers.ghost import late_tags_cmd
        await late_tags_cmd(self.msg("/late_tags off", ADMIN_USER))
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
        anim = get_mock_bot().send_animation.call_args
        self.assertIn(anim.args[1], late_svc.LATE_GIFS, "a GIF from the owner's list")
        self.assertEqual(anim.kwargs.get("parse_mode"), "HTML")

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


class TestFixWindow(_Review):
    """After Done, late marks can be fixed for a day; the tag post is
    edited, not re-sent. No-show marks stay final (counters applied)."""

    async def _fix(self, data, user=ADMIN_USER):
        from handlers.ghost import late_fix_callback
        await late_fix_callback(self.call(data, user))

    async def _reviewed_with_tags(self):
        from handlers.ghost import late_tags_cmd
        await late_tags_cmd(self.msg("/late_tags on", ADMIN_USER))
        await self._game()
        await self._tap(f"ghost_yes_{self.rc_id}")
        await self._tap(f"ghost_late_{self.rc_id}_{A['id']}")
        await self._tap(f"ghost_tog_{self.rc_id}_{C['id']}")
        await self._tap(f"ghost_done_{self.rc_id}")

    async def test_fix_edits_the_tag_post(self):
        await self._reviewed_with_tags()
        self.assertEqual(len(self._tag_posts()), 1)
        await self._fix(f"latefix_o_{self.rc_id}")
        kb = get_mock_bot().edit_message_text.call_args.kwargs["reply_markup"]
        datas = [b.callback_data for b in kb.keyboard]
        self.assertNotIn(f"latefix_t_{self.rc_id}_{C['id']}", datas, "a no-show isn't offered")
        await self._fix(f"latefix_t_{self.rc_id}_{A['id']}")      # A was not late after all
        await self._fix(f"latefix_t_{self.rc_id}_{B['id']}")      # B was
        await self._fix(f"latefix_d_{self.rc_id}")
        self.assertEqual(late_svc.late_keys(self.rc_id), {f"u{B['id']}"})
        self.assertEqual(len(self._tag_posts()), 1, "edited, not posted again")
        cap = get_mock_bot().edit_message_caption.call_args.kwargs
        self.assertEqual(cap["message_id"], 777)
        self.assertTrue(f"@{B['username']}" in cap["caption"] and f"@{A['username']}" not in cap["caption"],
                        cap)

    async def test_a_no_show_cant_be_marked_late_in_the_fix(self):
        await self._reviewed_with_tags()
        await self._fix(f"latefix_t_{self.rc_id}_{C['id']}")
        self.assertNotIn(f"u{C['id']}", late_svc.late_keys(self.rc_id))

    async def test_button_works_for_a_day_then_quietly_expires(self):
        import handlers.ghost as g
        await self._reviewed_with_tags()
        g._late_fix[(CHAT_ID, self.rc_id)]["at"] -= 23 * 3600     # still open next day-ish
        await self._fix(f"latefix_t_{self.rc_id}_{B['id']}")
        self.assertIn(f"u{B['id']}", late_svc.late_keys(self.rc_id))
        g._late_fix[(CHAT_ID, self.rc_id)]["at"] -= 3600 + 1      # past a day
        await self._fix(f"latefix_t_{self.rc_id}_{A['id']}")
        self.assertIn(f"u{A['id']}", late_svc.late_keys(self.rc_id), "expired: nothing changed")
        ans = get_mock_bot().answer_callback_query.call_args
        self.assertFalse(ans.kwargs.get("show_alert"), "no pop-up, just a quiet toast")


class TestAccountMerge(_Review):

    async def test_late_marks_follow_a_merged_account(self):
        from services.account_merge import _merge_rows
        await self._game()
        g1 = self.rc_id
        await self._game()
        g2 = self.rc_id
        L, T = 2 ** 52 + 7, A["id"]
        late_svc.set_late(CHAT_ID, g1, user_id=L, late=True, marked_by=1)
        late_svc.set_late(CHAT_ID, g2, user_id=L, late=True, marked_by=1)
        late_svc.set_late(CHAT_ID, g2, user_id=T, late=True, marked_by=1)
        with db._cursor(commit=True) as cur:
            _merge_rows(cur, L, T)
        self.assertEqual(late_svc.late_keys(g1), {f"u{T}"})
        self.assertEqual(late_svc.late_keys(g2), {f"u{T}"}, "one mark per game, the Telegram one wins")
        rows = db.get_late_arrivals(g1)
        self.assertEqual(rows[0]["user_id"], T)


class TestAuditGuardsLateArrivals(_Review):

    async def test_clean_marks_pass_and_impossible_ones_are_caught(self):
        import data_audit
        await self._game()
        await self._tap(f"ghost_yes_{self.rc_id}")
        await self._tap(f"ghost_late_{self.rc_id}_{A['id']}")
        await self._tap(f"ghost_tog_{self.rc_id}_{C['id']}")
        await self._tap(f"ghost_done_{self.rc_id}")
        self.assertEqual(data_audit.run_chat(CHAT_ID, only=("stats",)), {"stats": []})
        late_svc.set_late(CHAT_ID, self.rc_id, user_id=C["id"], late=True, marked_by=1)   # a no-show
        late_svc.set_late(CHAT_ID, self.rc_id, user_id=424242, late=True, marked_by=1)   # not in the game
        found = data_audit.run_chat(CHAT_ID, only=("stats",))["stats"]
        self.assertTrue(any("both late and a no-show" in f for f in found), found)
        self.assertTrue(any("wasn't IN" in f for f in found), found)


class TestLateGif(_Review):

    async def _done(self, late=(), ghosts=()):
        await self._game()
        await self._tap(f"ghost_yes_{self.rc_id}")
        for u in late:
            await self._tap(f"ghost_late_{self.rc_id}_{u['id']}")
        for u in ghosts:
            await self._tap(f"ghost_tog_{self.rc_id}_{u['id']}")
        await self._tap(f"ghost_done_{self.rc_id}")

    async def test_a_random_gif_when_someone_was_late(self):
        await self._done(late=[A])
        bot = get_mock_bot()
        self.assertEqual(bot.send_animation.call_count, 1)
        url = bot.send_animation.call_args.args[1]
        self.assertIn(url, late_svc.LATE_GIFS)
        self.assertTrue(url.endswith(".gif"))
        self.assertIn(f"⏰ Late: @{A['username']}", bot.send_animation.call_args.kwargs["caption"])

    async def test_no_shows_alone_get_a_gif_too(self):
        # One GIF list for late players and no-shows alike (owner's choice,
        # 2026-12-15 — services/tag_gifs); it was text for no-shows before.
        await self._done(ghosts=[C])
        bot = get_mock_bot()
        self.assertEqual(bot.send_animation.call_count, 1)
        self.assertIn(bot.send_animation.call_args.args[1], late_svc.LATE_GIFS)
        self.assertEqual(len(self._tag_posts()), 1)

    async def test_a_gif_that_fails_falls_back_to_text(self):
        get_mock_bot().send_animation.side_effect = RuntimeError("wrong file identifier/HTTP URL specified")
        await self._done(late=[A])
        texts = [t for t in self.sent_texts() if t.startswith("📋 After")]
        self.assertEqual(len(texts), 1)
        self.assertIn(f"@{A['username']}", texts[0])

    def test_the_gif_list_is_the_owners_six(self):
        self.assertEqual(len(late_svc.LATE_GIFS), 6)
        self.assertTrue(all(u.startswith("https://") and u.endswith(".gif") for u in late_svc.LATE_GIFS))


class TestBigGameReviewFits(_Review):
    """Telegram refuses a keyboard of more than 100 buttons: with three per
    player ([name] [👻] [⏰]) a 34-player game's review would never post.
    Past the cap the rows go compact ([👻 name] [⏰]) — as many players as
    the review always fitted."""

    def _kb(self, n_in, n_out=0, show_out=False, selected=()):
        from bot_state import _build_ghost_select_keyboard
        ins = [{"user_id": 9000 + i, "first_name": f"P{i}"} for i in range(n_in)]
        outs = [{"user_id": 8000 + i, "first_name": f"O{i}"} for i in range(n_out)]
        return _build_ghost_select_keyboard(self.rc_id, ins, set(selected),
                                            out_users=outs, show_out=show_out)

    async def test_a_normal_game_keeps_three_buttons_each(self):
        await self._game()
        self.rc_id = _last_rc_id()
        for n in (22, 33):   # 33 × 3 + Done = exactly Telegram's 100
            kb = self._kb(n)
            self.assertEqual(len(kb.keyboard), n * 3 + 1)
            self.assertEqual(kb.keyboard[0].callback_data, f"ghost_info_{self.rc_id}")

    async def test_a_big_game_fits_and_the_name_marks_a_no_show(self):
        await self._game()
        self.rc_id = _last_rc_id()
        for n_in, n_out, show in ((34, 0, False), (40, 5, False), (40, 5, True), (48, 0, False)):
            kb = self._kb(n_in, n_out, show, selected={9000})
            self.assertLessEqual(len(kb.keyboard), 100, (n_in, n_out, show))
            self.assertEqual(kb.keyboard[0].callback_data, f"ghost_tog_{self.rc_id}_9000")
            self.assertTrue(kb.keyboard[0].text.startswith("👻 ✓ "))
            self.assertEqual(kb.keyboard[1].callback_data, f"ghost_late_{self.rc_id}_9000")


class TestNamesakesToldApart(_Review):
    """Two players called the same: the review, the late fix, the closing
    summary and the penalty panel all tell them apart (the user could not
    tell which Amit to mark)."""

    AMIT1 = {"id": 501, "first_name": "Amit", "last_name": None, "username": "amit_k"}
    AMIT2 = {"id": 502, "first_name": "amit", "last_name": None, "username": None}
    AMIT3 = {"id": 503, "first_name": "Amit", "last_name": None, "username": "amit_s"}

    async def _namesake_game(self):
        await self.toggle_ghost_tracking(self.msg("/toggle_ghost_tracking on", ADMIN_USER))
        await self.start_rc("Sunday")
        # The guest and the Amit without a username are there first or not at all.
        await self.set_in_for(self.msg("/sif AMIT", ADMIN_USER))
        for u in (self.AMIT1, self.AMIT2, self.AMIT3, A):
            await self.vote_in(u)
        self.assertNotIn(self.AMIT2["id"], [u.user_id for u in self.rc(0).inList])
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        self.rc_id = _last_rc_id()

    def test_labels_rule(self):
        from bot_state import namesake_labels
        users = [{"user_id": 1, "first_name": "Amit", "username": "amit_k"},
                 {"user_id": 2, "first_name": "Amit", "username": None},
                 {"user_id": 3, "first_name": "Bob", "username": "bob"},
                 {"user_id": None, "first_name": "amit", "proxy_name": "amit"}]
        self.assertEqual(namesake_labels(users), {1: "Amit (amit_k)", 2: "Amit", 3: "Bob", "amit": "amit (guest)"})
        self.assertFalse(any("@" in v for v in namesake_labels(users).values()), "a label, never a tag")
        two_bare = users[1:2] + [{"user_id": 4, "first_name": "AMIT", "username": None}]
        self.assertEqual(namesake_labels(two_bare), {2: "Amit (1)", 4: "AMIT (2)"})

    async def test_review_buttons_name_each_amit_differently(self):
        await self._namesake_game()
        await self._tap(f"ghost_yes_{self.rc_id}")
        labels = [t for t in self._buttons() if "mit" in t.lower()]
        self.assertEqual(sorted(labels), sorted(["Amit (amit_k)", "Amit (amit_s)", "AMIT (guest)"]))
        self.assertIn(A["first_name"], self._buttons())

    async def test_closing_summary_names_them_without_a_tag(self):
        from handlers.ghost import _late_summary
        await self._namesake_game()
        await self._tap(f"ghost_yes_{self.rc_id}")
        await self._tap(f"ghost_late_{self.rc_id}_{self.AMIT1['id']}")
        self.assertEqual(_late_summary(self.rc_id), "\n⏰ Late: Amit (amit_k)")

    async def test_penalty_panel_buttons_tell_them_apart_but_charge_by_name(self):
        db.update_chat_settings(CHAT_ID, dues_enabled=1, upi_vpa="club@upi")
        from services import dues as dues_svc
        dues_svc.seed_default_penalty_tiers(CHAT_ID)
        await self._namesake_game()
        from handlers.penalty_panel import send_penalty_panel, _sessions, _player_view
        await send_penalty_panel(CHAT_ID, self.rc_id, "Sunday", ghost_eligible=True)
        (cid, mid), session = next(iter(_sessions.items()))
        tier = db.get_penalty_tiers(CHAT_ID)[0]
        _, kb = _player_view(session, tier)
        texts = [b.text for b in kb.keyboard]
        for want in ("Amit (amit_k)", "Amit (amit_s)", "AMIT (guest)"):
            self.assertIn(want, texts)
        # The recorded name is untouched — the label is only for the button.
        self.assertEqual({m["member_name"] for m in session.members if m["_identity"] in (501, 503)},
                         {"Amit"})
