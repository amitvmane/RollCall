"""Whole-code review of 2026-12-25, second half: money, no-shows, schedules,
the web page's data, account merge. Each test fails on the code before it."""
import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytz

import db
from helpers import ADMIN_USER, CHAT_ID, USERS, _make_sent_msg
from mock_helpers import get_mock_bot, reset_db
from services import dues as dues_svc
from services import ghost as ghost_svc
from services import identity
from services import templates as tpl_svc
from test_dues_flow_2026_12_15 import _Base, _WebBase, _enable_dues
from test_dues_season import SeasonBase, _bump_ended_at

A, B, C = USERS[0], USERS[1], USERS[2]
BOOM = sqlite3.OperationalError("disk full")


def _member(u, name=None, username="same"):
    db.upsert_chat_member(CHAT_ID, u["id"], name or u["first_name"],
                          u["username"] if username == "same" else username)


def _link(alias, u):
    identity.link_identities(CHAT_ID, alias, canonical_user_id=u["id"], admin_user_id=1, admin_name="A")


# ── Money ───────────────────────────────────────────────────────────────────

class TestMoneyAllOrNothing(_Base):
    def setUp(self):
        super().setUp()
        _enable_dues()
        _member(A), _member(B)

    def _tier(self):
        return db.get_penalty_tiers(CHAT_ID)[0]["name"]

    async def test_a_penalty_whose_fund_row_failed_charges_nobody(self):
        with patch("db.add_fund_transaction", side_effect=BOOM), \
             patch("services.dues.db.add_fund_transaction", side_effect=BOOM):
            with self.assertRaises(sqlite3.OperationalError):
                dues_svc.mark_penalty(CHAT_ID, self._tier(), "@user1", 1, "Admin")
        self.assertEqual(self._balance(A["id"]), 0)

    async def test_an_import_with_a_name_two_members_share_writes_nothing(self):
        _member(A, "Amit"), _member(B, "Amit"), _member(C, "Ravi")
        with self.assertRaises(Exception):
            dues_svc.import_dues(CHAT_ID, "Ravi 100\nAmit 200", 1, "Admin")
        self.assertEqual(self._balance(C["id"]), 0)

    async def test_a_rolled_back_block_sends_no_webhook(self):
        with patch("db._flush_webhooks") as flush:
            with self.assertRaises(ValueError):
                with db.transaction():
                    db.add_dues_entry(CHAT_ID, None, A["id"], "User1", "adjustment", 5, "x", 1, "Admin")
                    raise ValueError
        flush.assert_not_called()
        self.assertEqual(self._balance(A["id"]), 0)

    async def test_a_caught_failure_inside_a_block_costs_only_itself(self):
        """Postgres: one failed statement used to void the whole block silently."""
        with db.transaction():
            db.add_dues_entry(CHAT_ID, None, A["id"], "User1", "adjustment", 5, "x", 1, "Admin")
            with self.assertRaises(Exception):
                with db._cursor(commit=True) as c:
                    c.execute("INSERT INTO no_such_table VALUES (1)")
            db.log_admin_action(CHAT_ID, 1, "Admin", "x")
        self.assertEqual(self._balance(A["id"]), 5)

    async def test_changing_a_tier_amount_keeps_the_rest(self):
        ditch = next(t for t in db.get_penalty_tiers(CHAT_ID) if t["is_ditch"])
        dues_svc.add_penalty_tier(CHAT_ID, ditch["name"], 777, "", 1, "Admin")
        now = db.get_penalty_tier(CHAT_ID, ditch["name"])
        self.assertEqual((now["amount"], bool(now["is_ditch"]), now["description"]),
                         (777, True, ditch["description"]))


class TestCollectorAddress(SeasonBase):
    def setUp(self):
        super().setUp()
        _enable_dues()
        for u in USERS[:3]:
            _member(u)

    def _set(self, u, **kw):
        return dues_svc.set_collector(CHAT_ID, u["first_name"], None, 1, "Admin",
                                      known_identity=u["id"], **kw)

    async def test_a_new_collector_never_keeps_the_old_ones_address(self):
        rc = await self.start_rc()
        self._set(A, rollcall_id=rc.id, collector_upi="a@ok")
        self._set(A, rollcall_id=rc.id)
        self.assertEqual(self.rc(0).collector_upi, "a@ok")      # same person: kept
        self._set(B, rollcall_id=rc.id)
        self.assertIsNone(self.rc(0).collector_upi)
        self.assertFalse(db.get_rollcall_in_chat(rc.id, CHAT_ID)["collector_upi"])

    async def test_nor_after_the_game_was_settled(self):
        rc = await self.start_rc()
        rc.event_fee = "300"
        rc.save()
        for u in USERS[:3]:
            await self.vote_in(u)
        self._set(A, rollcall_id=rc.id, collector_upi="a@ok")
        rc_id = rc.id
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        self._set(B, rollcall_id=rc_id)
        self.assertFalse(db.get_rollcall_in_chat(rc_id, CHAT_ID)["collector_upi"])
        self._set(A, rollcall_id=rc_id, collector_upi="a@ok")
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc_id)
        self._set(B, rollcall_id=rc_id)
        self.assertFalse(db.get_game_closure(rc_id)["collector_upi"])

    async def test_a_rollcall_number_that_does_not_exist_is_refused(self):
        await self.start_rc()
        with self.assertRaises(Exception):
            self._set(A, rc_number=8)
        self.assertIsNone(getattr(self.rc(0), "collector_uid", None))

    async def test_picker_sets_the_one_tapped_of_two_namesakes(self):
        _member(A, "Amit"), _member(B, "Amit")
        await self.start_rc("First")
        await self.start_roll_call(self.msg("/src Second", ADMIN_USER))
        second = self.rc(1).id
        await self.end_roll_call(self.msg("/erc played ::1", ADMIN_USER))    # Second is #1 now
        if self.rc(1) is not None:
            from services.rollcalls import end_rollcall
            await end_rollcall(CHAT_ID, 0, 1, "A")
        await self.pick_collector_callback(self.call(f"pickcol_{second}_{B['id']}", ADMIN_USER))
        self.assertEqual((self.rc(0).id, self.rc(0).collector_uid), (second, B["id"]))


class TestFeeReading(_Base):
    async def _fee(self, text, players):
        rc = await self.start_rc()
        rc.event_fee = text
        for u in players:
            await self.vote_in(u)
        return rc

    async def test_individual_fee_and_web_read_the_first_amount(self):
        from services.settings import get_individual_fee
        from services.web import get_rollcalls_by_group_token, get_group_web_token
        for text, want in (("600 + 200", "300"), ("₹1,201", "600.5")):
            self.mgr.clear_cache()
            reset_db()
            rc = await self._fee(text, [A, B])
            self.assertEqual(float(want), get_individual_fee(CHAT_ID)["individual_fee"], text)
            self.assertIn(want, rc.finishList())
            self.assertEqual(rc.per_head_fee(), want)
            data = get_rollcalls_by_group_token(get_group_web_token(CHAT_ID))
            self.assertEqual(data["rollcalls"][0]["fee_per_head"], want)

    async def test_no_amount_or_nobody_in_shows_none(self):
        self.assertIsNone((await self._fee("free", [A])).per_head_fee())
        rc = self.rc(0)
        rc.event_fee = "100"
        await self.vote_out(A)
        self.assertIsNone(rc.per_head_fee())


class TestDuesScreens(_Base):
    def setUp(self):
        super().setUp()
        _enable_dues()

    async def test_who_owes_says_how_many_more(self):
        from handlers.payment_panel import send_payment_panel
        for i in range(23):
            db.add_dues_entry(CHAT_ID, None, 5000 + i, f"P{i}", "adjustment", 10, "x", 1, "Admin")
        get_mock_bot().send_message.reset_mock()
        await send_payment_panel(CHAT_ID)
        self.assertIn("+3 more", self.sent_texts()[-1])

    async def test_a_double_tapped_apply_charges_once(self):
        await self.start_rc("Game")
        self.rc(0).event_fee = "300"
        self.rc(0).save()
        await self.vote_in(A)
        rc_id = self.rc(0).id
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        from handlers.penalty_panel import send_penalty_panel
        if not self.penalty_panel_sessions:
            await send_penalty_panel(CHAT_ID, rc_id, "Game")
        (key,) = self.penalty_panel_sessions
        s = self.penalty_panel_sessions[key]
        tier = next(t for t in db.get_penalty_tiers(CHAT_ID) if not t["is_ditch"])
        s.active_tier, s.selections[tier["name"]] = tier["name"], {0}
        data = self._apply_data(s)
        async with self.mgr.get_chat_write_lock(CHAT_ID):       # both taps arrive while something else runs
            taps = [asyncio.ensure_future(self.penalty_panel_callback(self.call(data, ADMIN_USER, message_id=key[1])))
                    for _ in range(2)]
            await asyncio.sleep(0.01)
        await asyncio.gather(*taps)
        self.assertEqual(self._balance(A["id"]), tier["amount"])

    def _apply_data(self, s):
        from handlers.penalty_panel import _player_view
        tier = db.get_penalty_tier(CHAT_ID, s.active_tier)
        try:
            _, kb = _player_view(s, tier)
        except TypeError:
            _, kb = _player_view(s, s.active_tier, tier)
        return next(b.callback_data for b in kb.keyboard if "Save" in b.text)

    async def test_a_panel_for_a_huge_game_stays_under_100_buttons(self):
        from handlers import penalty_panel as pp
        tier = db.get_penalty_tiers(CHAT_ID)[0]
        s = pp._PenaltySession(
            CHAT_ID, 1, "Big", [{"user_id": i, "member_name": f"P{i}", "_identity": i} for i in range(1, 131)],
            False, active_tier=tier["name"])
        try:
            text, kb = pp._player_view(s, tier)
        except TypeError:
            text, kb = pp._player_view(s, tier["name"], tier)
        self.assertLessEqual(len(kb.keyboard), 100)
        self.assertIn("+34 more", text)

    async def test_dues_report_answers_a_non_admin(self):
        db.update_chat_settings(CHAT_ID, admin_rights=1)
        get_mock_bot().get_chat_member.return_value.status = "member"
        get_mock_bot().send_message.reset_mock()
        await self.dues_report_cmd(self.msg("/dues_report", A))
        self.assertIn("Admin only", self.sent_texts()[-1])

    async def test_only_subsidies_the_fund_covers_are_offered(self):
        db.add_fund_transaction(CHAT_ID, None, "topup", 60, "seed", 1, "Admin")
        rc_id = await self._ended_game("G", "300", [A, B])
        from handlers.dues import show_settle_confirm
        get_mock_bot().send_message.reset_mock()
        await show_settle_confirm(CHAT_ID, rc_id, "G")
        labels = " ".join(b.text for b in self.last_sent_markup().keyboard)
        self.assertIn("50", labels)
        self.assertNotIn("100", labels.replace(" ", ""))


class TestWebDues(_WebBase):
    async def test_switching_dues_on_starts_history_now(self):
        db.update_chat_settings(CHAT_ID, dues_enabled=0)
        rc_id = await self._ended_game("Cash game", "300", [A])
        _bump_ended_at(rc_id, -3600)
        self.assertEqual(self.post("/enable", {}).status_code, 204)
        self.assertEqual(db.get_unsettled_rollcalls(CHAT_ID), [])

    async def test_ticking_paid_keeps_this_games_address(self):
        old = await self._ended_game("Old", "300", [A, B])
        dues_svc.set_collector(CHAT_ID, "User1", None, 1, "Admin", rollcall_id=old,
                               known_identity=A["id"], collector_upi="old@ok")
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=old)
        new = await self._ended_game("New", "300", [A, B])
        dues_svc.set_collector(CHAT_ID, "User1", None, 1, "Admin", rollcall_id=new,
                               known_identity=A["id"], collector_upi="new@ok")
        r = self.post(f"/game/{new}/collector", {"user_id": A["id"], "paid_ground": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(db.get_rollcall_in_chat(new, CHAT_ID)["collector_upi"], "new@ok")

    async def test_currency_and_address_can_change_together(self):
        r = self.client.patch(f"/api/v1/web/group/{self.gt}/dues/settings",
                              json={"id_token": self._tok(), "currency": "USD", "upi_vpa": "paypal.me/amit"})
        self.assertEqual(r.status_code, 204, r.text)
        self.assertEqual(db.get_or_create_chat(CHAT_ID)["upi_vpa"], "paypal.me/amit")


# ── No-shows ────────────────────────────────────────────────────────────────

class TestNoShowsOfMergedPeople(_WebBase):
    async def _merged(self):
        """A, who also has a no-show from when they were the guest "Ravi"."""
        _member(A)
        await self.toggle_ghost_tracking(self.msg("/toggle_ghost_tracking on", ADMIN_USER))
        await self.start_rc("Old")
        await self.set_in_for(self.msg("/sif Ravi", ADMIN_USER))
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        _link("Ravi", A)
        db.increment_ghost_count(CHAT_ID, -1, "Ravi", proxy_name="Ravi")

    async def _played(self, title, *users):
        """Voted straight in — the bot asks people with no-shows to confirm first."""
        from services.voting import vote_in
        rc = await self.start_rc(title)
        for u in users:
            await vote_in(CHAT_ID, u["id"], u["first_name"], u["username"])
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        return rc.id

    def _count(self):
        return identity.combined_ghost_count(CHAT_ID, user_id=A["id"])

    async def test_clearing_someone_clears_every_name_they_have(self):
        await self._merged()
        db.increment_ghost_count(CHAT_ID, A["id"], "User1")
        self.assertEqual(self._count(), 2)
        ghost_svc.clear_absent(CHAT_ID, 1, "A", target_user_id=A["id"])
        self.assertEqual(self._count(), 0)

    async def test_clear_all_leaves_nothing(self):
        await self._merged()
        db.increment_ghost_count(CHAT_ID, B["id"], "User2")
        ghost_svc.clear_absent(CHAT_ID, 1, "A")
        self.assertEqual(ghost_svc.ghost_leaderboard(CHAT_ID), [])

    async def test_coming_to_a_game_forgives_a_no_show_under_the_old_name(self):
        await self._merged()
        rc_id = await self._played("Now", A)
        ghost_svc.forgive_attendees(CHAT_ID, rc_id, db.get_rollcall_in_users(rc_id), set())
        self.assertEqual(self._count(), 0)

    async def test_two_names_on_one_game_are_forgiven_once(self):
        _member(A)
        await self.toggle_ghost_tracking(self.msg("/toggle_ghost_tracking on", ADMIN_USER))
        db.increment_ghost_count(CHAT_ID, A["id"], "User1")
        db.increment_ghost_count(CHAT_ID, A["id"], "User1")
        db.increment_ghost_count(CHAT_ID, -1, "Ravi", proxy_name="Ravi")
        from services.voting import vote_in
        await self.start_rc("Both")
        from services.proxy import set_in_for
        await vote_in(CHAT_ID, A["id"], "User1", "user1")
        await set_in_for(CHAT_ID, 1, "A", "Ravi")
        rc_id = self.rc(0).id
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        _link("Ravi", A)
        in_users = db.get_rollcall_in_users(rc_id)
        self.assertEqual(len(in_users), 2)
        self.assertEqual(self._count(), 3)
        ghost_svc.forgive_attendees(CHAT_ID, rc_id, in_users, set())
        self.assertEqual(self._count(), 2)

    async def test_a_second_web_review_of_the_same_game_changes_nothing(self):
        await self._merged()
        rc_id = await self._ended_game("Now", None, [A, B])
        db.increment_ghost_count(CHAT_ID, B["id"], "User2")
        db.increment_ghost_count(CHAT_ID, B["id"], "User2")

        def done():
            return self.client.post(f"/api/v1/web/group/{self.gt}/ghost/review",
                                    json={"id_token": self._tok(), "rollcall_id": rc_id, "ghost_user_ids": []})
        # Both requests looked at the pending list before either wrote.
        real, stale = db.get_unprocessed_rollcalls, db.get_unprocessed_rollcalls(CHAT_ID, days=365)
        self.assertEqual(done().status_code, 200)
        locked = self.mgr.get_chat_write_lock(CHAT_ID)
        with patch("db.get_unprocessed_rollcalls",
                   side_effect=lambda *a, **k: real(*a, **k) if locked.locked() else stale):
            self.assertEqual(done().status_code, 404)
        self.assertEqual(db.get_ghost_count(CHAT_ID, B["id"]), 1)


# ── Stats of guests ─────────────────────────────────────────────────────────

class TestGuestStats(_WebBase):
    async def _guest_game(self, *names):
        await self.start_rc()
        for n in names:
            await self.set_in_for(self.msg(f"/sif {n}", ADMIN_USER))
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))

    def _public(self, name):
        from services.stats import web_group_stats
        return web_group_stats(self.gt, lookup_name=name)["personal"]

    async def test_a_guest_with_a_members_name_is_found(self):
        _member(A, "Amit"), _member(ADMIN_USER)
        await self.start_rc()
        await self.vote_in({**A, "first_name": "Amit"})
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        with patch("services.proxy._check_guest_name"):    # as older builds filed it
            await self._guest_game("Amit")
        r = self.client.get(f"/api/v1/web/group/{self.gt}/stats/member", params={"name": "Amit"},
                            headers={"X-Identity-Token": self._tok()})
        self.assertEqual((r.status_code, r.json().get("kind")), (200, "proxy"), r.text)
        self.assertIsNotNone(self._public("Amit"))

    async def test_a_guest_name_that_is_a_member_is_not_shown_to_link_holders(self):
        _member(A)
        await self._guest_game("Ravi")
        _link("Ravi", A)
        self.assertIsNone(self._public("Ravi"))

    async def test_rank_whatever_the_capitals(self):
        from services.stats import member_stats
        await self._guest_game("Ravi")
        self.assertEqual(member_stats(CHAT_ID, proxy_name="RAVI")["rank"], 1)


# ── Schedules ───────────────────────────────────────────────────────────────

class TestNextOpen(_WebBase):
    TZ = pytz.timezone("Asia/Kolkata")

    def _tpl(self, name="game", **kw):
        tpl_svc.upsert_template(CHAT_ID, name, 1, "A", title="Game")
        return tpl_svc.set_schedule(CHAT_ID, name, 1, "A", schedule_time="09:00", **kw)

    def _next(self, name="game"):
        t = tpl_svc.get_one_template(CHAT_ID, name)["next_open_at"]
        return t and datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(self.TZ)

    async def test_every_recurrence_has_one_in_the_groups_timezone(self):
        now = datetime.now(self.TZ)
        for kw in (dict(recurrence_type="daily"), dict(recurrence_type="weekly", schedule_day="sunday"),
                   dict(recurrence_type="biweekly", schedule_day="sunday"),
                   dict(recurrence_type="monthly", monthly_day=5)):
            with self.subTest(kw["recurrence_type"]):
                self._tpl(**kw)
                when = self._next()
                self.assertIsNotNone(when)
                self.assertEqual((when.hour, when.minute), (9, 0))
                self.assertGreaterEqual(when, now)
        self.assertEqual(when.day, 5)

    async def test_none_when_off_or_ending_first(self):
        self._tpl(recurrence_type="daily", expires_at=(datetime.now(self.TZ) - timedelta(days=2)).strftime("%Y-%m-%d"))
        self.assertIsNone(self._next())
        self._tpl(recurrence_type="daily")
        tpl_svc.disable_schedule(CHAT_ID, "game", 1, "A")
        self.assertIsNone(self._next())

    async def test_the_page_gets_daily_ones_and_one_offs(self):
        self._tpl(recurrence_type="daily")
        tpl_svc.schedule_once(CHAT_ID, fire_at_iso="2099-01-01T03:30:00Z", title="Once",
                              admin_user_id=1, admin_name="A")
        r = self.client.get(f"/api/v1/web/group/{self.gt}")
        self.assertEqual(r.status_code, 200, r.text)
        ups = r.json()["upcoming"]
        self.assertEqual(len(ups), 2)
        self.assertTrue(all(u["next_open_at"] for u in ups), ups)

    async def test_two_one_offs_in_one_second_are_two(self):
        with patch("services.templates.time.time", return_value=1_800_000_000):
            for t in ("One", "Two"):
                tpl_svc.schedule_once(CHAT_ID, fire_at_iso="2099-01-01T03:30:00Z", title=t,
                                      admin_user_id=1, admin_name="A")
        self.assertEqual(sorted(p["display_title"] for p in tpl_svc.list_pending_once(CHAT_ID)), ["One", "Two"])

    async def test_a_time_with_an_offset_is_stored_as_utc(self):
        r = self.client.post(f"/api/v1/web/group/{self.gt}/scheduled-rollcalls", json={
            "id_token": self._tok(), "title": "G", "scheduled_at": "2099-01-01T09:00:00.000+05:30"})
        self.assertEqual((r.status_code, r.json().get("scheduled_at")), (201, "2099-01-01T03:30:00Z"), r.text)
        r = self.client.post(f"/api/v1/web/group/{self.gt}/scheduled-rollcalls", json={
            "id_token": self._tok(), "title": "G", "scheduled_at": "2099-01-01T99:00:00Z"})
        self.assertEqual(r.status_code, 422)

    async def test_full_group_warning_names_the_game_not_the_hidden_template(self):
        import check_reminders
        tpl_svc.schedule_once(CHAT_ID, fire_at_iso="2020-01-01T03:30:00Z", title="Sunday Cricket",
                              admin_user_id=1, admin_name="A")
        for i in range(3):
            await self.start_roll_call(self.msg(f"/src G{i}", ADMIN_USER))
        get_mock_bot().send_message.reset_mock()
        await check_reminders._fire_scheduled_rollcalls()
        warning = next(t for t in self.sent_texts() if "Could not auto-start" in t)
        self.assertIn("Sunday Cricket", warning)
        self.assertNotIn("__once", warning)

    async def test_daily_schedule_is_listed_and_selected_with_the_rest(self):
        from handlers import templates as h
        self._tpl(recurrence_type="daily")
        await self.list_templates(self.msg("/templates", ADMIN_USER))
        self.assertIn("every day 09:00", self.sent_texts()[-1])
        h._sched_selection[CHAT_ID] = set()
        await self.schedules_toggle_callback(self.call("sched_selall", ADMIN_USER))
        self.assertEqual([t["name"] for t in h._scheduled_templates(CHAT_ID)], ["game"])
        self.assertEqual(h._sched_selection[CHAT_ID], {"game"})

    async def test_commands_say_what_is_wrong_and_take_any_spacing(self):
        with patch("services.templates.upsert_template",
                   side_effect=__import__("exceptions").incorrectParameter("Pick a shorter name.")):
            await self.set_template(self.msg('/set_template x "Title"', ADMIN_USER))
        self.assertIn("Pick a shorter name.", self.sent_texts()[-1])
        tpl_svc.upsert_template(CHAT_ID, "game", 1, "A", title="Game")
        await self.start_template(self.msg("/start_template  game", ADMIN_USER))
        self.assertIsNotNone(self.rc(0))


# ── Login link, admin commands, health ──────────────────────────────────────

class TestLoginLinkForNamesakes(_WebBase):
    async def test_by_user_id(self):
        _member(A, "Amit", None), _member(B, "Amit", None), _member(ADMIN_USER)
        url = f"/api/v1/web/group/{self.gt}/issue-weblogin"
        self.assertEqual(self.client.post(url, json={"id_token": self._tok(), "member_name": "Amit"}).status_code, 409)
        r = self.client.post(url, json={"id_token": self._tok(), "user_id": B["id"]})
        self.assertEqual(r.status_code, 201, r.text)
        with db._cursor() as c:
            c.execute("SELECT tg_user_id FROM web_direct_login_tokens ORDER BY expires_at DESC LIMIT 1")
            self.assertEqual(c.fetchone()["tg_user_id"], B["id"])
        self.assertEqual(self.client.post(url, json={"id_token": self._tok()}).status_code, 400)


class TestAdminReplies(_Base):
    async def test_a_full_audit_page_fits_one_message(self):
        db.get_or_create_chat(CHAT_ID)
        for i in range(60):
            db.log_admin_action(CHAT_ID, 1, "Admin", "set_template", target_name="N" * 60, details="d<&" * 60)
        get_mock_bot().send_message.reset_mock()
        await self.audit_log_command(self.msg("/audit_log 50", ADMIN_USER))
        text = self.sent_texts()[-1]
        self.assertIn("Admin", text)
        import html
        import re
        self.assertLessEqual(len(html.unescape(re.sub(r"<[^>]+>", "", text))), 4096)
        self.assertGreaterEqual(text.count("•"), 50)

    async def test_a_token_nobody_received_is_revoked(self):
        from handlers.admin import gentoken_command
        m = self.msg("/gentoken", ADMIN_USER)
        m.chat.type, m.chat.title = "supergroup", "G"

        async def send(to, *a, **k):
            if to == ADMIN_USER["id"]:
                raise RuntimeError("Forbidden: bot can't initiate conversation")
            return _make_sent_msg()
        get_mock_bot().send_message.side_effect = send
        await gentoken_command(m)
        with db._cursor() as c:
            c.execute("SELECT COUNT(*) AS n FROM api_tokens WHERE revoked_at IS NULL")
            self.assertEqual(c.fetchone()["n"], 0)

    async def test_a_long_no_show_board_is_still_posted(self):
        await self.toggle_ghost_tracking(self.msg("/toggle_ghost_tracking on", ADMIN_USER))
        for i in range(120):
            db.increment_ghost_count(CHAT_ID, 9000 + i, "Player With A Long Name " + str(i) + "x" * 30)
        get_mock_bot().send_message.reset_mock()
        await self.stats_command(self.msg("/stats ghost", ADMIN_USER))
        self.assertTrue(self.sent_texts())
        self.assertTrue(all(len(t) <= 4096 for t in self.sent_texts()))

    async def test_broadcast_skips_web_only_groups(self):
        from identity_space import is_local_chat
        local = -(2 ** 52) - 1
        self.assertTrue(is_local_chat(local))
        db.get_or_create_chat(CHAT_ID), db.get_or_create_chat(local)
        get_mock_bot().send_message.reset_mock()
        await self.broadcast(self.msg("/broadcast hello", ADMIN_USER))
        to = [c.args[0] for c in get_mock_bot().send_message.call_args_list if "hello" in str(c.args[1])]
        self.assertIn(CHAT_ID, to)
        self.assertNotIn(local, to)


class TestPushDelivery(_Base):
    async def test_sent_with_a_lifetime_and_a_timeout(self):
        from services import push
        with patch("pywebpush.webpush") as wp:
            push._send_one({"endpoint": "https://fcm.googleapis.com/fcm/send/c", "p256dh": "k", "auth": "a"},
                           "{}", "pem")
        self.assertGreater(wp.call_args.kwargs["ttl"], 0)
        self.assertGreater(wp.call_args.kwargs["timeout"], 0)


# ── Account merge ───────────────────────────────────────────────────────────

class TestAccountMerge(_Base):
    TG = 7001

    def setUp(self):
        super().setUp()
        from services import principals
        from identity_space import local_user_id
        _enable_dues()
        with db._cursor(commit=True) as c:
            c.execute(f"INSERT INTO principals (display_name) VALUES ({db.ph()})", ("Ravi E",))
            c.execute("SELECT MAX(id) AS id FROM principals")
            self.local = local_user_id(c.fetchone()["id"])
        principals.for_telegram(self.TG, "Ravi")

    async def test_keys_dues_and_membership_move(self):
        from services import account_merge
        db.upsert_chat_member(CHAT_ID, self.local, "Ravi E", None)
        db.upsert_chat_member(CHAT_ID, self.TG, "Ravi", None)
        db.mark_member_inactive(CHAT_ID, self.TG)
        db.insert_api_token(token_hash="h", chat_id=CHAT_ID, scopes="read", label="x",
                            issued_by_user_id=self.local, expires_at=None)
        await account_merge.merge(self.local, self.TG, "Ravi")
        self.assertTrue(db.is_active_chat_member(CHAT_ID, self.TG))
        with db._cursor() as c:
            c.execute("SELECT issued_by_user_id AS u FROM api_tokens")
            self.assertEqual(c.fetchone()["u"], self.TG)

    async def test_a_failure_moving_dues_leaves_both_accounts_as_they_were(self):
        from services import account_merge
        db.upsert_chat_member(CHAT_ID, self.local, "Ravi E", None)
        db.add_dues_entry(CHAT_ID, None, self.local, "Ravi E", "adjustment", 150, "x", 1, "A")
        with patch.object(account_merge, "_move_dues", side_effect=BOOM):
            with self.assertRaises(sqlite3.OperationalError):
                await account_merge.merge(self.local, self.TG, "Ravi")
        self.assertIsNone(account_merge.merged_into(self.local))
        self.assertTrue(db.is_active_chat_member(CHAT_ID, self.local))


class TestPanelRecord(_Base):
    async def test_what_was_drawn_is_remembered(self):
        from handlers import lifecycle
        rc = await self.start_rc()
        lifecycle._panel_drawn.clear()
        kb = SimpleNamespace(keyboard=[])
        with patch.object(lifecycle, "markup_sig", return_value="sig"):
            lifecycle.record_panel(CHAT_ID, 1, rc, 77, drawn=("text", kb))
        self.assertEqual(lifecycle._panel_drawn[(CHAT_ID, rc.id)], ("text", "sig"))
