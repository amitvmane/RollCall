"""
The yearly and monthly reviews (services/review.py) and the 1 Jan post.

The review is the one post a whole group reads closely, so every number must
hold on real-shaped data:
  - each game counts once per person, under all their names (a guest add
    and their own vote on one game, merged later, is one game and one
    player in that game);
  - a game belongs to the day it was played, in the group's time zone —
    not to when the bot closed it (a 31 Dec game closed on 1 Jan is 2026);
  - cancelled games are not games;
  - a group whose games start mid-year is reviewed from that day, and the
    post says so; late drops say from when they were recorded;
  - nobody plays more games than the period had; no percentage over 100;
  - on 1 Jan the yearly post follows the December card, once, not in shh.
"""
from datetime import date, datetime
from unittest.mock import AsyncMock, patch

import pytz

import db
from helpers import IntegrationBase, ADMIN_USER, CHAT_ID, USERS, get_mock_bot
from services import identity as identity_svc, review

A, B, C = USERS[0], USERS[1], USERS[2]
IST = pytz.timezone("Asia/Kolkata")


def _set_dates(rid, *, finalize=None, created=None, ended=None, cancelled=None):
    sets, vals = [], []
    for col, v in (("finalize_date", finalize), ("created_at", created), ("ended_at", ended)):
        if v is not None:
            sets.append(f"{col} = {db.ph()}")
            vals.append(v)
    if cancelled is not None:
        sets.append(f"is_cancelled = {db.ph()}")
        vals.append(bool(cancelled))
    with db._cursor(commit=True) as cur:
        cur.execute(f"UPDATE rollcalls SET {', '.join(sets)} WHERE id = {db.ph()}", (*vals, rid))


def _last_rollcall_id():
    with db._cursor() as cur:
        cur.execute(f"SELECT MAX(id) FROM rollcalls WHERE chat_id = {db.ph()}", (CHAT_ID,))
        row = cur.fetchone()
    return list(row.values())[0] if isinstance(row, dict) else row[0]


class _Games(IntegrationBase):

    async def game(self, day: str, ins=(), outs=(), guests=(), *, hour=19, cancelled=False):
        """One completed game played on `day` (YYYY-MM-DD, local IST) at `hour`."""
        await self.start_rc("Game " + day)
        for u in ins:
            await self.vote_in(u)
        for u in outs:
            await self.vote_out(u)
        for g in guests:
            await self.set_in_for(self.msg(f"/sif {g}", ADMIN_USER))
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        rid = _last_rollcall_id()
        y, m, d = (int(x) for x in day.split("-"))
        played = IST.localize(datetime(y, m, d, hour, 0))
        _set_dates(rid, finalize=played.isoformat(),
                   ended=played.astimezone(pytz.utc).strftime("%Y-%m-%d %H:%M:%S"),
                   cancelled=cancelled or None)
        return rid

    def year(self, year=2026, now=date(2027, 1, 1)):
        return review.year_review(CHAT_ID, year, now=now)


class TestReviewCounts(_Games):

    async def test_two_of_your_names_on_one_game_is_one_game_and_one_player(self):
        await self.game("2026-03-01", ins=[A], guests=["Ghosty"])
        await self.game("2026-03-08", guests=["Ghosty"])
        identity_svc.link_identities(CHAT_ID, "Ghosty", canonical_user_id=A["id"],
                                     admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        r = self.year()
        me = next(p for p in r["people"] if p["key"] == ("real", A["id"]))
        self.assertEqual((me["played"], me["voted"]), (2, 2))
        self.assertEqual([g["players"] for g in r["games"]], [1, 1])
        self.assertEqual((r["turnouts"], r["players"], r["avg_players"]), (2, 1, 1.0))
        self.assertEqual(len(r["people"]), 1, "the merged guest name is not a second person")

    async def test_a_game_belongs_to_the_day_it_was_played(self):
        """31 Dec, 23:00 IST — closed by the bot on 1 Jan. It is a 2026 game."""
        rid = await self.game("2026-12-31", ins=[A], hour=23)
        _set_dates(rid, ended="2027-01-01 06:00:00")
        await self.game("2026-12-20", ins=[A])
        self.assertEqual(self.year(2026)["game_count"], 2)
        self.assertEqual(self.year(2027, now=date(2027, 12, 31))["game_count"], 0)

    async def test_a_game_with_no_set_time_uses_the_groups_day_not_utc(self):
        """Opened 31 Dec 19:00 UTC = 1 Jan 00:30 IST: a 2027 game in India."""
        rid = await self.game("2026-06-01", ins=[A])
        _set_dates(rid, created="2026-12-31 19:00:00", ended="2027-01-01 08:00:00")
        with db._cursor(commit=True) as cur:
            cur.execute(f"UPDATE rollcalls SET finalize_date = NULL WHERE id = {db.ph()}", (rid,))
        self.assertEqual(self.year(2026)["game_count"], 0)
        self.assertEqual(self.year(2027, now=date(2027, 2, 1))["game_count"], 1)

    async def test_cancelled_games_are_not_games(self):
        await self.game("2026-04-01", ins=[A, B])
        await self.game("2026-04-08", ins=[A, B], cancelled=True)
        r = self.year()
        self.assertEqual(r["game_count"], 1)
        self.assertTrue(all(p["played"] <= 1 for p in r["people"]))

    async def test_nobody_exceeds_the_games_and_no_percentage_over_100(self):
        await self.game("2026-05-01", ins=[A, B], guests=["Ravi"])
        await self.game("2026-05-08", ins=[A], outs=[B], guests=["Ravi"])
        await self.game("2026-05-15", ins=[A, C])
        identity_svc.link_identities(CHAT_ID, "Ravi", canonical_user_id=A["id"],
                                     admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        r = self.year()
        for p in r["people"]:
            self.assertLessEqual(p["played"], r["game_count"])
            self.assertEqual(sum(p["answers"].values()), p["voted"])
        body = review.text(r, "Club")
        import re
        self.assertTrue(all(int(x) <= 100 for x in re.findall(r"\((\d+)%\)", body)), body)
        self.assertIn(f"1. {A['first_name']} — 3 of 3 (100%)", body)
        self.assertIn(f"💯 Every game: {A['first_name']}", body)

    async def test_ties_share_a_rank(self):
        await self.game("2026-05-01", ins=[A, B, C])
        await self.game("2026-05-08", ins=[A, B])
        body = review.text(self.year(), "Club")
        self.assertIn(f"1. {A['first_name']} — 2 of 2", body)
        self.assertIn(f"1. {B['first_name']} — 2 of 2", body)
        self.assertIn(f"3. {C['first_name']} — 1 of 2", body)


class TestReviewPeriod(_Games):

    async def test_reviewed_from_the_first_game_on_record_and_says_so(self):
        await self.game("2026-03-14", ins=[A, B])
        await self.game("2026-03-21", ins=[A])
        r = self.year()
        self.assertEqual(r["start"], date(2026, 3, 14))
        body = review.text(r, "Club")
        self.assertIn("📅 14 Mar – 31 Dec 2026", body)
        self.assertIn("Games are on record from 14 Mar 2026", body)
        self.assertNotIn("(so far)", body)

    async def test_a_full_year_when_older_games_are_on_record(self):
        await self.game("2025-11-02", ins=[A])
        await self.game("2026-03-14", ins=[A, B])
        await self.game("2026-03-21", ins=[A])
        body = review.text(self.year(), "Club")
        self.assertIn("📅 1 Jan – 31 Dec 2026", body)
        self.assertNotIn("on record from", body)
        self.assertIn("🏟 Games played: 2", body)

    async def test_the_running_year_says_so_far(self):
        await self.game("2026-03-14", ins=[A, B])
        await self.game("2026-03-21", ins=[A])
        body = review.text(self.year(now=date(2026, 12, 14)), "Club")
        self.assertIn("14 Dec 2026 (so far)", body)

    async def test_late_drops_say_from_when_they_were_recorded(self):
        await self.game("2026-03-14", ins=[A, B])
        rid = await self.game("2026-11-01", ins=[A])
        with db._cursor(commit=True) as cur:
            p = db.ph()
            cur.execute(f"INSERT INTO late_drops (rollcall_id, chat_id, user_id, user_name, "
                        f"minutes_before, dropped_at) VALUES ({p}, {p}, {p}, {p}, {p}, {p})",
                        (rid, CHAT_ID, B["id"], B["first_name"], 60, "2026-10-28 10:00:00"))
        body = review.text(self.year(), "Club")
        self.assertIn("⏱ Late drop-outs: 1 (recorded from 28 Oct 2026)", body)

    async def test_month_by_month_covers_every_month_in_the_period(self):
        await self.game("2026-10-04", ins=[A, B])
        await self.game("2026-12-06", ins=[A])
        body = review.text(self.year(), "Club")
        self.assertIn("📊 Month by month: Oct 1 · Nov 0 · Dec 1", body)

    async def test_month_review_uses_the_same_rules(self):
        await self.game("2026-11-30", ins=[A], guests=["Ghosty"], hour=23)
        await self.game("2026-12-06", ins=[A, B])
        identity_svc.link_identities(CHAT_ID, "Ghosty", canonical_user_id=A["id"],
                                     admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        nov = review.month_review(CHAT_ID, 2026, 11, now=date(2026, 12, 14))
        self.assertEqual((nov["game_count"], nov["turnouts"]), (1, 1))


class TestNewYearPost(_Games):
    """periodic_jobs._monthly_digests on 1 Jan: December's card, then the
    year in review — once, and never in shh mode."""

    async def _run_at(self, when):
        import periodic_jobs
        fixed = IST.localize(when)

        class _Now(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

        bot = get_mock_bot()
        if not isinstance(bot.send_photo, AsyncMock):
            bot.send_photo = AsyncMock()
        with patch.object(periodic_jobs, "datetime", _Now), \
                patch("utils.card_gen.month_wrapup_card", return_value=b"png"):
            await periodic_jobs._monthly_digests()
        return bot

    async def _year_of_games(self):
        await self.game("2026-12-06", ins=[A, B])
        await self.game("2026-12-13", ins=[A])
        # The job only visits groups with a rollcall opened in the last 400
        # days by the real clock; these games are dated by finalize_date.

    def _review_posts(self):
        return [t for t in self.sent_texts() if "2026 in review" in t]

    async def test_posted_once_on_new_years_day_after_the_december_card(self):
        await self._year_of_games()
        bot = get_mock_bot()
        bot.send_photo = AsyncMock()
        await self._run_at(datetime(2027, 1, 1, 9, 5))
        self.assertEqual(bot.send_photo.call_count, 1, "December card first")
        self.assertEqual(len(self._review_posts()), 1)
        body = self._review_posts()[0]
        self.assertIn("🏟 Games played: 2", body)
        self.assertIn("📅 6 Dec – 31 Dec 2026", body)
        await self._run_at(datetime(2027, 1, 1, 9, 6))
        await self._run_at(datetime(2027, 1, 2, 9, 0))
        self.assertEqual(len(self._review_posts()), 1, "never twice")

    async def test_a_restart_between_the_card_and_the_review_still_posts_the_review(self):
        await self._year_of_games()
        import db as _db
        _db.set_system_config(f"monthly_digest:{CHAT_ID}", "2027-01")   # card stamped, then a crash
        bot = get_mock_bot()
        bot.send_photo = AsyncMock()
        await self._run_at(datetime(2027, 1, 1, 9, 10))
        self.assertEqual(len(self._review_posts()), 1)
        self.assertEqual(bot.send_photo.call_count, 0, "the card is not posted twice")
        await self._run_at(datetime(2027, 1, 1, 9, 11))
        self.assertEqual(len(self._review_posts()), 1, "never twice")

    async def test_caught_up_on_the_2nd_but_not_after_the_3rd(self):
        await self._year_of_games()
        await self._run_at(datetime(2027, 1, 4, 10, 0))
        self.assertEqual(self._review_posts(), [])
        await self._run_at(datetime(2027, 1, 2, 10, 0))
        self.assertEqual(len(self._review_posts()), 1)

    async def test_not_before_nine_and_not_in_shh_mode(self):
        await self._year_of_games()
        await self._run_at(datetime(2027, 1, 1, 8, 59))
        self.assertEqual(self._review_posts(), [])
        self.mgr.set_shh_mode(CHAT_ID, True)
        await self._run_at(datetime(2027, 1, 1, 9, 30))
        self.assertEqual(self._review_posts(), [])

    async def test_not_in_other_months(self):
        await self._year_of_games()
        await self._run_at(datetime(2026, 12, 1, 10, 0))
        self.assertEqual(self._review_posts(), [])


class TestStatsYearCommand(_Games):

    async def test_stats_year_shows_the_same_review(self):
        await self.game("2026-03-14", ins=[A, B])
        await self.game("2026-03-21", ins=[A])
        from handlers.stats import stats_command
        await stats_command(self.msg("/stats year 2026", A))
        self.assertTrue(any("2026 in review" in t and "🏟 Games played: 2" in t for t in self.sent_texts()),
                        self.sent_texts())

    async def test_stats_month_and_bad_input(self):
        await self.game("2026-03-14", ins=[A, B])
        await self.game("2026-03-21", ins=[A])
        from handlers.stats import stats_command
        await stats_command(self.msg("/stats month 2026-03", A))
        self.assertTrue(any("March 2026 in review" in t for t in self.sent_texts()), self.sent_texts())
        await stats_command(self.msg("/stats year 1999", A))
        self.assertTrue(any(t.startswith("Usage: /stats year") for t in self.sent_texts()))
        await stats_command(self.msg("/stats month 2026-13", A))
        self.assertTrue(any(t.startswith("Usage: /stats month") for t in self.sent_texts()))


class TestMergeNudge(_Games):
    """Late December: guest names that look like a member are named in the
    group before the review, so admins can merge them first."""

    async def _run_at(self, when):
        import periodic_jobs
        fixed = IST.localize(when)

        class _Now(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

        with patch.object(periodic_jobs, "datetime", _Now):
            await periodic_jobs._review_merge_nudges()

    def _nudges(self):
        return [t for t in self.sent_texts() if t.startswith("🧹 The 2026 review")]

    async def test_names_the_pending_guests_once_from_the_20th(self):
        await self.game("2026-12-06", ins=[A])
        with patch("services.proxy._check_guest_name"):    # as older builds filed it
            await self.game("2026-12-13", guests=[A["first_name"]])   # same name, not merged
        await self._run_at(datetime(2026, 12, 19, 12, 0))
        self.assertEqual(self._nudges(), [])
        await self._run_at(datetime(2026, 12, 20, 10, 0))
        self.assertEqual(len(self._nudges()), 1)
        self.assertIn(A["first_name"], self._nudges()[0])
        await self._run_at(datetime(2026, 12, 22, 10, 0))
        self.assertEqual(len(self._nudges()), 1, "once a year")

    async def test_silent_when_nothing_is_pending(self):
        await self.game("2026-12-06", ins=[A], guests=["Zebediah Quill"])
        await self._run_at(datetime(2026, 12, 21, 10, 0))
        self.assertEqual(self._nudges(), [])


class TestWebReview(_Games):
    """The web Stats tab shows the same text (web parity for /stats year)."""

    def _get(self, **q):
        from fastapi.testclient import TestClient
        from api.main import app
        token = db.get_or_create_chat(CHAT_ID).get("group_web_token")
        if not token:
            from services.web import get_group_web_token
            token = get_group_web_token(CHAT_ID)
        return TestClient(app).get(f"/api/v1/web/group/{token}/review", params=q)

    async def test_same_text_as_the_post(self):
        await self.game("2026-03-14", ins=[A, B])
        await self.game("2026-03-21", ins=[A])
        res = self._get(year=2026)
        self.assertEqual(res.status_code, 200, res.text)
        today = review.today(CHAT_ID)
        expected = review.text(review.year_review(CHAT_ID, 2026, now=today),
                               db.get_or_create_chat(CHAT_ID).get("group_name") or "This group")
        self.assertEqual(res.json()["text"], expected)
        self.assertIn("March 2026 in review", self._get(year=2026, month=3).json()["text"])

    async def test_refuses_the_future_and_bad_input(self):
        self.assertEqual(self._get(year=2099).status_code, 400)
        self.assertEqual(self._get(year=2026, month=13).status_code, 422)
        self.assertEqual(self._get().status_code, 422)


class TestAuditGuardsTheReview(_Games):
    """The nightly audit compares the review's all-time count with the
    leaderboard, person by person — and it bites when they part."""

    async def test_clean_data_passes_and_a_miscount_is_caught(self):
        import data_audit
        await self.game("2026-05-01", ins=[A, B], guests=["Ghosty"])
        await self.game("2026-05-08", ins=[A])
        identity_svc.link_identities(CHAT_ID, "Ghosty", canonical_user_id=A["id"],
                                     admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        self.assertEqual(data_audit.run_chat(CHAT_ID, only=("stats",)), {"stats": []})
        real = db.get_completed_game_rows
        with patch.object(db, "get_completed_game_rows",
                          lambda chat: [r for r in real(chat) if r["user_id"] != B["id"]] +
                          [r for r in real(chat) if r["user_id"] == A["id"]][:1]):
            found = data_audit.run_chat(CHAT_ID, only=("stats",))["stats"]
        self.assertTrue(any("missing from the review" in f for f in found), found)


class TestMilestonePost(_Games):
    """One grouped milestone post per game, on every end path — the web end
    used to drop it (and a games milestone, once collected, is gone)."""

    def setUp(self):
        super().setUp()
        from services import badges
        self._saved = badges.GAMES_MILESTONES
        badges.GAMES_MILESTONES = (1,)
        self.addCleanup(setattr, badges, "GAMES_MILESTONES", self._saved)

    def _milestone_posts(self):
        return [t for t in self.sent_texts() if t.startswith("🎉 Milestones")]

    async def test_erc_posts_one_grouped_message(self):
        await self.start_rc("Sunday")
        await self.vote_in(A)
        await self.vote_in(B)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        self.assertEqual(self._milestone_posts(), [
            f"🎉 Milestones — 'Sunday'\n🏅 1st game with the group: {A['first_name']} and {B['first_name']}"])

    async def test_a_web_end_announces_milestones_too(self):
        from fastapi.testclient import TestClient
        from api.main import app
        from api.identity import issue_identity_token
        import os
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"}))
        await self.start_rc("Sunday")
        await self.vote_in(A)
        db.set_web_admin(CHAT_ID, ADMIN_USER["id"], "Admin")
        token = db.get_or_create_chat(CHAT_ID).get("group_web_token")
        if not token:
            from services.web import get_group_web_token
            token = get_group_web_token(CHAT_ID)
        res = TestClient(app).post(f"/api/v1/web/group/{token}/end-rollcall",
                                   json={"id_token": issue_identity_token(ADMIN_USER["id"])})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self._milestone_posts(), [
            f"🎉 Milestones — 'Sunday'\n🏅 1st game with the group: {A['first_name']}"])

    async def test_quiet_in_shh_mode(self):
        self.mgr.set_shh_mode(CHAT_ID, True)
        await self.start_rc("Sunday")
        await self.vote_in(A)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        self.assertEqual(self._milestone_posts(), [])


class TestYearReviewDryRunRecount(_Games):
    """scripts/year_review_preview.py's recount is independent of the review:
    it agrees on honest data and catches a review that files games wrongly."""

    def _recount(self, year=2026):
        import importlib.util
        import os
        path = os.path.join(os.path.dirname(__file__), "..", "scripts", "year_review_preview.py")
        spec = importlib.util.spec_from_file_location("_yr_preview", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.recount(CHAT_ID, year)

    async def test_agrees_with_the_review(self):
        await self.game("2026-03-01", ins=[A, B], guests=["Ghosty"])
        await self.game("2026-12-31", ins=[A], hour=23)      # closed on 1 Jan: still 2026
        await self.game("2025-12-30", ins=[A, B], outs=[C])  # last year; C a member
        identity_svc.link_identities(CHAT_ID, "Ghosty", canonical_user_id=C["id"],
                                     admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        r, ind = self.year(), self._recount()
        self.assertEqual(r["game_count"], len(ind["games"]))
        members = {p["key"][1]: p["played"] for p in r["people"] if p["kind"] == "real"}
        self.assertEqual(members, ind["members"])
        self.assertEqual(ind["members"], {A["id"]: 2, B["id"]: 1, C["id"]: 1})

    async def test_catches_a_review_that_files_a_game_in_the_wrong_year(self):
        # Break it: the review files every game by when the bot CLOSED it.
        rid = await self.game("2026-12-31", ins=[A], hour=23)
        _set_dates(rid, ended="2026-12-31 20:00:00")          # 01:30 on 1 Jan, IST
        real = review.game_day

        def by_close(row, tz):
            return real({"ended_at": row.get("ended_at")}, tz)

        with patch.object(review, "game_day", by_close):
            r = self.year()
        ind = self._recount()
        self.assertEqual(len(ind["games"]), 1)
        self.assertNotEqual(r["game_count"], len(ind["games"]), "the recount must notice")

    async def test_every_line_of_the_post_agrees_and_a_wrong_line_is_caught(self):
        await self.game("2026-03-01", ins=[A, B], guests=["Ghosty", "Gus"])
        await self.game("2026-03-08", ins=[A, B, C])
        await self.game("2026-05-02", ins=[A], guests=["gus"])
        await self.game("2025-12-30", ins=[A, B], outs=[C])
        identity_svc.link_identities(CHAT_ID, "Ghosty", canonical_user_id=C["id"],
                                     admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        mod = self._module()
        r = self.year()
        body = review.text(r, "G")
        ind = mod.full_recount(CHAT_ID, 2026)
        self.assertEqual(mod.check_text(body, ind, 2026), [])
        for a, b in [("Games played: 3", "Games played: 4"),
                     ("Different players: 4", "Different players: 5"),
                     ("— 3 of 3 (100%)", "— 2 of 3 (67%)")]:
            self.assertIn(a, body)
            self.assertTrue(mod.check_text(body.replace(a, b), ind, 2026), a)

    def _module(self):
        import importlib.util
        import os
        path = os.path.join(os.path.dirname(__file__), "..", "scripts", "year_review_preview.py")
        spec = importlib.util.spec_from_file_location("_yr_preview2", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
