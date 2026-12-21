"""
Every stats count comes from game history, by one rule per number.

Reported 2026-12-10 from prod: "Played: 53 of 111 games, Voted in: 43 of 111"
— played more games than voted in. "Voted in" read user_stats.total_rollcalls,
a counter that was never incremented before 2026-06-03, while "Played" reads
the games themselves. The vote tallies were the same kind of counter (taps,
only since January 2026), summed with guests' per-game counts on the group
card, and the leaderboard and portal started from that counter table — so a
member whose games all predate it was missing from both.

Each test wipes the counters after the games, which is exactly what an older
member's data looks like in prod.
"""
import db
from helpers import IntegrationBase, ADMIN_USER, CHAT_ID, USERS
from services import identity as identity_svc, stats as stats_svc

A, B, C = USERS[0], USERS[1], USERS[2]


def _wipe_counters(user_id=None):
    """What a member who played before the counters existed looks like."""
    with db._cursor() as cur:
        if user_id is None:
            cur.execute("DELETE FROM user_stats")
        else:
            cur.execute(f"DELETE FROM user_stats WHERE user_id = {db.ph()}", (user_id,))


class TestStatsFromHistory(IntegrationBase):

    async def _game(self, ins=(), outs=(), maybes=()):
        await self.start_rc("Game")
        for u in ins:
            await self.vote_in(u)
        for u in outs:
            await self.vote_out(u)
        for u in maybes:
            await self.vote_maybe(u)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))

    async def test_voted_in_is_never_below_played(self):
        for _ in range(3):
            await self._game(ins=[A])
        await self._game(outs=[A])
        _wipe_counters(A["id"])
        p = stats_svc.personal_stats(CHAT_ID, A["id"])
        self.assertEqual(p["sessions_attended"], 3)
        self.assertEqual(p["total_sessions_voted"], 4)
        self.assertEqual(p["voting_rate"], 100.0)

    async def test_answers_are_one_per_game_and_add_up_to_voted_in(self):
        await self.start_rc("Flip-flop")
        await self.vote_in(A)
        await self.vote_out(A)
        await self.vote_in(A)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        await self._game(maybes=[A])
        p = stats_svc.personal_stats(CHAT_ID, A["id"])
        self.assertEqual((p["total_in_votes"], p["total_out_votes"], p["total_maybe_votes"]), (1, 0, 1))
        self.assertEqual(p["total_in_votes"] + p["total_out_votes"] + p["total_maybe_votes"]
                         + p.get("total_waitlist_finals", 0), p["total_sessions_voted"])

    async def test_member_with_only_old_games_is_on_the_leaderboard(self):
        await self._game(ins=[A, B])
        _wipe_counters(A["id"])
        names = {e["user_id"] for e in stats_svc.leaderboard(CHAT_ID)["entries"]}
        self.assertIn(A["id"], names)
        self.assertEqual(db.get_user_rank_in_chat(CHAT_ID, A["id"]) is not None, True)

    async def test_portal_lists_a_group_from_old_games(self):
        await self._game(ins=[A])
        await self._game(outs=[A])
        _wipe_counters(A["id"])
        rows = {r["chat_id"]: r for r in db.get_user_voted_chats(A["id"])}
        self.assertIn(CHAT_ID, rows)
        self.assertEqual((rows[CHAT_ID]["sessions_attended"], rows[CHAT_ID]["total_voted"]), (1, 2))

    async def test_group_answers_count_games_for_members_and_guests_alike(self):
        await self.start_rc("Flip-flop")
        await self.vote_in(A)
        await self.vote_out(A)
        await self.vote_in(A)
        await self.vote_out(B)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        _wipe_counters()
        g = stats_svc.group_stats(CHAT_ID)
        self.assertEqual((g["real_vote_in"], g["real_vote_out"], g["real_vote_maybe"]), (1, 1, 0))

    async def test_merged_guest_is_one_player_and_rank_is_within_players(self):
        await self.start_rc("Guest game")
        await self.set_in_for(self.msg("/sif Ghosty", ADMIN_USER))
        await self.vote_in(A)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        await self._game(ins=[A], outs=[B])           # B voted, never played
        identity_svc.link_identities(CHAT_ID, "Ghosty", canonical_user_id=A["id"],
                                     admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        g = stats_svc.group_stats(CHAT_ID)
        self.assertEqual(g["real_participants"] + g["proxy_participants"], 1)
        lb = stats_svc.leaderboard(CHAT_ID)["entries"]
        self.assertEqual([e["user_id"] for e in lb], [A["id"]])
        self.assertIsNone(db.get_user_rank_in_chat(CHAT_ID, B["id"]))
        b = stats_svc.member_stats(CHAT_ID, user_id=B["id"])
        self.assertIsNone(b["rank"])
        # The CSV export still lists everyone who voted.
        self.assertIn(B["first_name"], stats_svc.export_stats_csv(CHAT_ID))

    async def test_a_game_with_two_of_your_names_counts_once(self):
        """An admin added "Ghosty" as a guest and A also voted IN on the same
        game; Ghosty is later merged into A. That is one game for A, not two
        — every screen summed each name's games (Played 3 of 2 games)."""
        await self.start_rc("Both names")
        await self.set_in_for(self.msg("/sif Ghosty", ADMIN_USER))
        await self.vote_in(A)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        await self.start_rc("Guest only")
        await self.set_in_for(self.msg("/sif Ghosty", ADMIN_USER))
        await self.vote_out(A)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        await self._game(ins=[A])
        identity_svc.link_identities(CHAT_ID, "Ghosty", canonical_user_id=A["id"],
                                     admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        p = stats_svc.personal_stats(CHAT_ID, A["id"])
        self.assertEqual((p["sessions_attended"], p["total_sessions_voted"]), (3, 3))
        # Game 2: A said OUT but played as Ghosty — the answer is IN.
        self.assertEqual((p["total_in_votes"], p["total_out_votes"]), (3, 0))
        board = {e["user_id"]: e for e in stats_svc.leaderboard(CHAT_ID)["entries"]}
        self.assertEqual((board[A["id"]]["sessions_attended"], board[A["id"]]["total_sessions_voted"]),
                         (3, 3))
        row = {r["chat_id"]: r for r in db.get_user_voted_chats(A["id"])}[CHAT_ID]
        self.assertEqual((int(row["sessions_attended"]), int(row["total_voted"])), (3, 3))
        # List slots still count rows: Ghosty and A both held one in game 1.
        self.assertEqual(stats_svc.group_stats(CHAT_ID)["total_attendance_slots"], 4)
        import data_audit
        self.assertEqual(data_audit.run_chat(CHAT_ID, only=("stats",)), {"stats": []})

    async def test_ending_on_the_waitlist_is_an_answer_too(self):
        await self.start_rc("Full")
        await self.wait_limit(self.msg("/set_limit 1", ADMIN_USER))
        await self.vote_in(A)
        await self.vote_in(B)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        p = stats_svc.personal_stats(CHAT_ID, B["id"])
        self.assertEqual(p["total_sessions_voted"], 1)
        self.assertEqual(p["total_in_votes"] + p["total_out_votes"] + p["total_maybe_votes"]
                         + p["total_waitlist_finals"], 1)

    async def test_portal_upcoming_games_for_a_member_from_before_the_counters(self):
        """The portal's "upcoming" list picked groups by user_stats row, so a
        long-time member who hadn't voted since mid-2026 saw nothing coming
        up in their own group. Found by tests/test_no_counter_reads.py."""
        await self._game(ins=[A])
        _wipe_counters(A["id"])
        db.create_scheduled_rollcall(CHAT_ID, "Next Sunday", "2099-01-04T07:00:00+00:00",
                                     ADMIN_USER["id"], "Admin")
        titles = [r["title"] for r in db.get_user_upcoming_scheduled_rollcalls(A["id"])]
        self.assertEqual(titles, ["Next Sunday"])
        self.assertEqual(db.get_user_upcoming_scheduled_rollcalls(424242), [])

    async def test_portal_upcoming_games_skip_a_group_they_left(self):
        """Game rows outlive membership; someone who left or was removed must
        not keep seeing that group's schedule."""
        await self._game(ins=[A])
        db.create_scheduled_rollcall(CHAT_ID, "Next Sunday", "2099-01-04T07:00:00+00:00",
                                     ADMIN_USER["id"], "Admin")
        db.upsert_chat_member(CHAT_ID, A["id"], A["first_name"])
        db.mark_member_inactive(CHAT_ID, A["id"])
        self.assertEqual(db.get_user_upcoming_scheduled_rollcalls(A["id"]), [])

    async def test_portal_lists_a_group_played_only_under_a_merged_guest_name(self):
        """Every game under a guest name later merged into the member: the
        leaderboard credits them, so the portal must list the group too (the
        nightly audit checks exactly this pair)."""
        await self.start_rc("Guest game")
        await self.set_in_for(self.msg("/sif Ghosty", ADMIN_USER))
        await self.vote_in(B)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        db.upsert_chat_member(CHAT_ID, A["id"], A["first_name"])    # a member who never voted
        identity_svc.link_identities(CHAT_ID, "Ghosty", canonical_user_id=A["id"],
                                     admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        rows = {r["chat_id"]: r for r in db.get_user_voted_chats(A["id"])}
        self.assertIn(CHAT_ID, rows)
        self.assertEqual(int(rows[CHAT_ID]["sessions_attended"]), 1)

    async def test_bot_wide_answers_are_one_per_game(self):
        """Owner's bot-wide stats summed the tap counters too."""
        await self.start_rc("Flip-flop")
        await self.vote_in(A)
        await self.vote_out(A)
        await self.vote_in(A)
        await self.vote_out(B)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        await self.start_rc("Rained off")
        await self.vote_in(C)
        await self.cancel_roll_call(self.msg("/xrc rain", ADMIN_USER))
        _wipe_counters()
        b = stats_svc.bot_stats()
        self.assertEqual((b["sum_in_votes"], b["sum_out_votes"], b["sum_maybe_votes"]), (1, 1, 0))
