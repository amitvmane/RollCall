"""A guest's name is the same guest whatever the capitals (owner, 2026-12-16).

Prod 2026-12-15: "Mohan" one week and "mohan" the next were one person on
the leaderboard but two on /stats, and could even be two entries on one
list. Now:
  * typing a guest name uses the spelling the group already has — on the
    list, else in its history (/sif, /sof, /smf, the web page, the API, the
    group link's guest vote all go through services/proxy);
  * every count reads history already written in two spellings as one guest:
    games, streaks, no-shows, forgiving, clearing, removal, merges, totals,
    the year review and the nightly audit.
Members are matched by @username only, never by a typed first name.
"""
import unittest
from unittest.mock import patch

import data_audit
import db
from exceptions import duplicateProxy
from helpers import IntegrationBase, ADMIN_USER, CHAT_ID, USERS
from services import admin as admin_svc
from services import ghost as ghost_svc
from services import identity as identity_svc
from services import proxy as proxy_svc
from services import review as review_svc
from services import stats as stats_svc

A, B, C = USERS[:3]
ADMIN = (ADMIN_USER["id"], "Admin")


def _as_typed(chat_id, rc, name):
    """The old behaviour: every spelling stored as typed (prod history)."""
    return name


class GuestBase(IntegrationBase):

    async def sif(self, name, **kw):
        return await proxy_svc.set_in_for(CHAT_ID, *ADMIN, name, **kw)

    async def game(self, guests=(), ins=(A,), no_shows=(), legacy=False):
        """A finished game. legacy=True stores guest names exactly as typed."""
        await self.start_rc("Game")
        for u in ins:
            await self.vote_in(u)
        ctx = patch.object(proxy_svc, "_known_spelling", _as_typed, create=True) if legacy else None
        if ctx:
            ctx.start()
            free = patch.object(proxy_svc, "require_own_name")       # history from before the rule
            free.start()
        try:
            for g in guests:
                await self.sif(g)
        finally:
            if ctx:
                ctx.stop()
                free.stop()
        rc_id = self.rc().id
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        if no_shows is not None:
            ghost_svc.review_session(CHAT_ID, rc_id, set(no_shows))
        return rc_id

    def guest_names_on(self, rc_id):
        return [u["proxy_name"] for u in db.get_rollcall_in_users(rc_id) if u.get("proxy_name")]

    def board_entry(self, name):
        board = stats_svc.leaderboard(CHAT_ID, limit=1000, players_only=False)["entries"]
        hits = [e for e in board if e["kind"] != "real"
                and (e["display_name"] or "").casefold() == name.casefold()]
        self.assertEqual(len(hits), 1, f"{name} on the board {len(hits)} times")
        return hits[0]


class TestTypingAName(GuestBase):

    async def test_same_name_other_capitals_is_not_a_second_entry(self):
        await self.start_rc("Game")
        await self.sif("Mohan")
        with self.assertRaises(duplicateProxy):
            await self.sif("mohan")
        await proxy_svc.set_out_for(CHAT_ID, *ADMIN, "MOHAN")
        names = [u.user_id for u in self.rc().inList + self.rc().outList if isinstance(u.user_id, str)]
        self.assertEqual(names, ["Mohan"])

    async def test_next_game_uses_the_groups_spelling(self):
        first = await self.game(guests=["Mohan"])
        second = await self.game(guests=["mohan"])
        self.assertEqual(self.guest_names_on(first), ["Mohan"])
        self.assertEqual(self.guest_names_on(second), ["Mohan"])

    async def test_most_used_spelling_wins_over_history_in_two_spellings(self):
        await self.game(guests=["mohan"], legacy=True)
        await self.game(guests=["Mohan"], legacy=True)
        await self.game(guests=["Mohan"], legacy=True)
        rc = await self.game(guests=["MOHAN"])
        self.assertEqual(self.guest_names_on(rc), ["Mohan"])

    async def test_a_spelling_the_group_has_used_is_kept(self):
        await self.game(guests=["Mohan", "mohan"], legacy=True)
        rc = await self.game(guests=["mohan"])
        self.assertEqual(self.guest_names_on(rc), ["mohan"])

    async def test_extra_spaces_are_one_space(self):
        rc = await self.game(guests=["  Mohan    Kumar "])
        self.assertEqual(self.guest_names_on(rc), ["Mohan Kumar"])

    async def test_a_new_name_is_kept_as_typed(self):
        rc = await self.game(guests=["deepak"])
        self.assertEqual(self.guest_names_on(rc), ["deepak"])

    async def test_a_listed_members_first_name_is_refused_and_username_is_the_member(self):
        from exceptions import alreadyInList, nameTaken
        await self.start_rc("Game")
        await self.vote_in(B)
        with self.assertRaises(nameTaken) as cm:       # a second "user2" would read like B
            await self.sif(B["first_name"].lower())
        self.assertIn("@" + B["username"], str(cm.exception))
        with self.assertRaises(alreadyInList):         # "@USER2" is B, already IN
            await proxy_svc.set_in_for(CHAT_ID, *ADMIN, "@" + B["username"].upper(),
                                       allow_member=True)
        rc = self.rc()
        self.assertEqual([u.user_id for u in rc.inList], [B["id"]])

    async def test_web_guest_vote_without_member_rights_uses_the_same_rule(self):
        await self.game(guests=["Mohan"])
        await self.start_rc("Game")
        await proxy_svc.set_in_for(CHAT_ID, *ADMIN, "mohan", allow_member=False)
        self.assertEqual([u.user_id for u in self.rc().inList], ["Mohan"])

    async def test_web_group_link_vote_reports_the_recorded_name(self):
        from services.web import vote_by_token, _ensure_web_token
        await self.game(guests=["Mohan"])
        await self.start_rc("Game")
        out = await vote_by_token(_ensure_web_token(self.rc()), "  mohan ", "in")
        self.assertEqual([u.user_id for u in self.rc().inList], ["Mohan"])
        self.assertEqual((out["voter_name"], out["voter_status"]), ("Mohan", "in"))
        again = await vote_by_token(_ensure_web_token(self.rc()), "MOHAN", "in")
        self.assertFalse(again["changed"], "a repeat tap is not a new vote")
        self.assertEqual(len(self.rc().inList), 1)

    async def test_telegram_sif_announces_the_groups_spelling(self):
        await self.game(guests=["Mohan"])
        await self.start_rc("Game")
        from helpers import get_mock_bot
        get_mock_bot().send_message.reset_mock()
        await self.set_in_for(self.msg("/sif mohan", ADMIN_USER))
        said = " ".join(self.sent_texts())
        self.assertIn("Mohan", said)
        self.assertNotIn("mohan", said)

    async def test_remove_by_name_any_capitals(self):
        await self.start_rc("Game")
        await self.sif("Mohan")
        admin_svc.delete_user_from_rollcall(CHAT_ID, 0, "mohan", *ADMIN)
        self.assertEqual(self.rc().inList, [])


class TestHistoryInTwoSpellings(GuestBase):
    """Games already stored as "Mohan" and "mohan" (prod data)."""

    async def build(self):
        await self.game(guests=["Mohan"], legacy=True)
        await self.game(guests=["mohan"], legacy=True)
        await self.game(guests=["Mohan"], legacy=True)
        await self.game(guests=["mohan"], legacy=True, no_shows=["mohan"])

    async def test_every_number_agrees(self):
        await self.build()
        for spelling in ("Mohan", "mohan", "MOHAN"):
            p = stats_svc.proxy_stats(CHAT_ID, spelling)
            self.assertEqual((p["sessions_attended"], p["total_sessions_voted"]), (3, 4), spelling)
            self.assertEqual(p["best_streak"], 3, spelling)
            self.assertEqual(p["current_streak"], 0, spelling)
            self.assertEqual(p["ghost_count"], 1, spelling)
        e = self.board_entry("Mohan")
        self.assertEqual((e["sessions_attended"], e["total_sessions_voted"]), (3, 4))
        gs = stats_svc.group_stats(CHAT_ID)
        self.assertEqual(gs["proxy_participants"], 1)
        self.assertEqual(db.get_group_attendance_totals(CHAT_ID)["proxy_participants"], 1)
        self.assertEqual(data_audit.check_stats(CHAT_ID), [])
        today = review_svc.today(CHAT_ID)
        r = review_svc.year_review(CHAT_ID, today.year, now=today)
        guests = [p for p in r["people"] if p["kind"] == "proxy"]
        self.assertEqual([(p["played"], p["voted"]) for p in guests], [(3, 4)])

    async def test_no_shows_under_either_spelling_are_one_count(self):
        await self.build()
        # Another no-show, now typed the other way: one row takes it.
        await self.game(guests=["Mohan"], legacy=True, no_shows=["Mohan"])
        self.assertEqual(db.get_ghost_count_by_proxy_name(CHAT_ID, "mohan"), 2)
        self.assertEqual(db.get_ghost_count_by_proxy_name(CHAT_ID, "Mohan"), 2)
        board = [r for r in db.get_ghost_leaderboard(CHAT_ID) if r["proxy_name"]]
        self.assertEqual([r["ghost_count"] for r in board], [2])
        self.assertEqual(identity_svc.combined_ghost_count(CHAT_ID, proxy_name="MOHAN"), 2)
        self.assertEqual(proxy_svc.check_proxy_ghost_reconfirmation_needed(
            CHAT_ID, "mohan")["ghost_count"], 2)

    async def test_attending_forgives_whatever_the_spelling(self):
        await self.build()                                    # 1 no-show, on "mohan"
        await self.game(guests=["Mohan"], legacy=True, no_shows=[])   # attended as "Mohan"
        self.assertEqual(db.get_ghost_count_by_proxy_name(CHAT_ID, "Mohan"), 0)

    async def test_clear_absent_by_name_clears_every_spelling(self):
        await self.build()
        await self.game(guests=["Mohan"], legacy=True, no_shows=["Mohan"])
        rec = ghost_svc.find_ghost_record(CHAT_ID, "MOHAN")
        self.assertEqual(rec["ghost_count"], 2)
        db.reset_ghost_count(CHAT_ID, -1, proxy_name="MOHAN")
        self.assertEqual(db.get_ghost_count_by_proxy_name(CHAT_ID, "mohan"), 0)

    async def test_taking_a_guest_off_todays_list_keeps_their_no_shows(self):
        await self.build()
        await self.start_rc("Game")
        await self.sif("Mohan")
        admin_svc.delete_user_from_rollcall(CHAT_ID, 0, "Mohan", *ADMIN)
        self.assertEqual(db.get_ghost_count_by_proxy_name(CHAT_ID, "Mohan"), 1)

    async def test_merged_into_a_member_counts_each_game_once(self):
        await self.build()
        await self.game(ins=[A, C])                           # C plays once as themself
        identity_svc.link_identities(CHAT_ID, "Mohan", canonical_user_id=C["id"],
                                     admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        p = stats_svc.personal_stats(CHAT_ID, C["id"])
        self.assertEqual((p["sessions_attended"], p["total_sessions_voted"]), (4, 5))
        self.assertEqual(p["ghost_count"], 1)
        self.assertFalse([e for e in stats_svc.leaderboard(CHAT_ID, limit=1000, players_only=False)["entries"]
                          if e["kind"] != "real"])
        self.assertEqual(data_audit.check_stats(CHAT_ID), [])


if __name__ == "__main__":
    unittest.main()
