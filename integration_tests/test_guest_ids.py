"""
Permanent guest ids (services/guest_ids): written with every guest entry; games
are counted by them. On an aged group with renames, merges, splits, no-shows, late
marks and money, every number counted through the ids must equal what the group
sees; an id stays with its person; what the writes filed is what working it all
out from scratch gives; and the comparison must bite.
"""
import asyncio
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import data_audit
import db
from exceptions import incorrectParameter, parameterMissing
from helpers import ADMIN_USER, CHAT_ID, USERS, get_mock_bot
from services import dues as dues_svc, ghost as ghost_svc, guest_ids, identity as identity_svc, proxy as proxy_svc, rename
from test_data_audit_legacy import LegacyGroup, _exec

A, B, C = USERS[:3]
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
WHO = {"admin_user_id": ADMIN_USER["id"], "admin_name": "Admin"}


def _ids():
    return {r["name_key"]: r["guest_id"] for r in guest_ids._rows(
        f"SELECT name_key, guest_id FROM guest_names WHERE chat_id = {db.ph()}", CHAT_ID)}


TABLES = ("guests", "guest_names", "guest_games")


def _all():
    return [guest_ids._rows(f"SELECT * FROM {t} ORDER BY 1, 2") for t in TABLES]


def _on(rollcall_id):
    return {r["name_key"]: r["guest_id"] for r in guest_ids._rows(
        f"SELECT name_key, guest_id FROM guest_games WHERE rollcall_id = {db.ph()}", rollcall_id)}


def _guest(gid):
    return guest_ids._rows(f"SELECT * FROM guests WHERE id = {db.ph()}", gid)[0]


class TestGuestIds(LegacyGroup):

    def setUp(self):
        super().setUp()
        p = patch.object(proxy_svc, "_check_guest_name")    # "+1" from an older build
        p.start()
        self.addCleanup(p.stop)

    async def _season(self):
        """The aged group, plus everything that can happen to a guest's name."""
        await self.build()
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        g1 = await self._game(ins=[A, B], guests=["Mohn", "+1"], fee=300, title="G1")
        await dues_svc.close_game(CHAT_ID, subsidy=0, admin_uid=ADMIN_USER["id"], admin_name="Admin",
                                  target_rollcall_id=g1)
        await self._game(ins=[A], guests=["mohn", "+1", "Zubin"], title="G2")
        g3 = await self._game(ins=[A], guests=["Mohn", "Pinto"], title="G3")
        ghost_svc.review_session(CHAT_ID, g3, {"Pinto"})
        g4 = await self._game(ins=[A, B], guests=["Mohn", "Zubi"], title="G4")
        db.set_late_arrival(CHAT_ID, g4, "pmohn", None, "Mohn", ADMIN_USER["id"])
        return g1, g3, g4

    def ok(self):
        before = _all()
        guest_ids.build(CHAT_ID)
        self.assertEqual(before, _all())             # filed as it happened: nothing left to do
        r = guest_ids.compare(CHAT_ID)
        self.assertEqual(r["problems"], [])
        return r

    async def test_every_number_is_the_same_through_every_change(self):
        g1, g3, g4 = await self._season()
        r = self.ok()
        self.assertGreater(r["numbers"], 100)
        mohn = _ids()["mohn"]

        await rename.rename(CHAT_ID, "Mohn ( Boss Friend )", guest="Mohn", **WHO)
        self.ok()
        ids = _ids()
        self.assertEqual({ids["mohn"], ids["mohn ( boss friend )"]}, {mohn})      # a new name, the same guest
        self.assertEqual(_guest(mohn)["name"], "Mohn ( Boss Friend )")

        identity_svc.link_identities(CHAT_ID, "Zubi", canonical_proxy_name="Zubin",
                                     admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        self.ok()
        ids = _ids()
        self.assertEqual(_guest(ids["zubi"])["merged_into_guest_id"], ids["zubin"])
        self.assertEqual(_guest(ids["raju"])["member_user_id"], C["id"])

        await rename.split(CHAT_ID, "Mohn ( Boss Friend )", "Mohn", [g1], **WHO)
        self.ok()
        ids = _ids()
        self.assertEqual(ids["mohn ( boss friend )"], mohn)
        self.assertNotEqual(ids["mohn"], mohn)                                   # someone else: a new id
        on = {(r["rollcall_id"], r["name_key"]): r["guest_id"] for r in guest_ids._rows("SELECT * FROM guest_games")}
        self.assertEqual(on[(g1, "mohn")], ids["mohn"])
        self.assertNotIn((g1, "mohn ( boss friend )"), on)

        identity_svc.unmerge_identity(CHAT_ID, "Zubi", admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        self.ok()
        self.assertIsNone(_guest(_ids()["zubi"])["merged_into_guest_id"])

    async def test_running_it_again_writes_nothing(self):
        await self._season()
        for t in TABLES:                             # a group from before the ids: all from its history
            _exec(f"DELETE FROM {t}")
        self.assertIn("without an id", "\n".join(guest_ids.compare(CHAT_ID)["problems"]))
        self.assertEqual(guest_ids.build_all(), 0)
        self.assertEqual(guest_ids.compare(CHAT_ID)["problems"], [])
        self.ok()

    async def test_every_plus_one_is_someone_else(self):
        g1, *_ = await self._season()
        g2 = guest_ids._rows("SELECT id FROM rollcalls WHERE title = 'G2'")[0]["id"]
        self.assertEqual(_on(g1)["mohn"], _on(g2)["mohn"])
        one, two = _on(g1)["+1"], _on(g2)["+1"]
        self.assertEqual(len({one, two, _ids()["+1"]}), 3)

        # An admin says who it was: the id goes along, and stays with them.
        await rename.rename(CHAT_ID, "Tariq", guest="+1", **WHO)
        self.ok()
        self.assertEqual((_ids()["tariq"], _on(g2)), (two, {**_on(g2), "tariq": two}))
        self.assertEqual(_guest(two)["name"], "Tariq")
        self.assertEqual(_on(g1)["+1"], one)
        # The other one was Tariq too: that id points at his.
        await rename.rename(CHAT_ID, "Tariq", guest="+1", **WHO)
        self.ok()
        self.assertEqual(_on(g1)["tariq"], two)
        self.assertEqual(_guest(one)["merged_into_guest_id"], two)
        # The next "+1" is nobody we know.
        g5 = await self._game(ins=[A], guests=["+1", "tariq"], title="G5")
        self.ok()
        self.assertNotIn(_on(g5)["+1"], (one, two))
        self.assertEqual(_on(g5)["tariq"], two)

    async def test_merging_plus_one_and_undoing_it_keeps_the_ids(self):
        g1, *_ = await self._season()
        one = _on(g1)["+1"]
        identity_svc.link_identities(CHAT_ID, "+1", canonical_proxy_name="Zubin", **WHO)
        self.ok()
        g5 = await self._game(ins=[A], guests=["+1"], title="G5")
        self.ok()
        for g in (g1, g5):
            self.assertEqual(_guest(_on(g)["+1"])["merged_into_guest_id"], _ids()["+1"])
        five = _on(g5)["+1"]
        identity_svc.unmerge_identity(CHAT_ID, "+1", **WHO)
        self.ok()
        self.assertEqual((_on(g1)["+1"], _on(g5)["+1"]), (one, five))
        self.assertIsNone(_guest(five)["merged_into_guest_id"])

    async def test_taken_off_and_added_again(self):
        await self.start_rc("G1")
        rc = self.rc().id
        for n in ("Mohn", "+1"):
            await self.set_in_for(self.msg(f"/sif {n}", ADMIN_USER))
        was = _on(rc)
        for n in ("Mohn", "+1"):
            self.assertTrue(db.delete_user_by_name(rc, n))
        self.assertEqual(_on(rc), {})
        self.ok()
        for n in ("mohn", "+1"):
            db.add_or_update_proxy_user(rc, n, "in")
        self.ok()
        self.assertEqual(_on(rc)["mohn"], was["mohn"])
        self.assertNotIn(_on(rc)["+1"], was.values())      # an id is never used again
        self.assertTrue(db.delete_user_by_id(rc, "+1"))
        self.assertNotIn("+1", _on(rc))
        self.ok()

    async def test_a_failure_never_costs_the_vote_or_the_payment(self):
        await self.start_rc("G1")
        rc = self.rc().id

        def broken(cur, chat_id, name, into=None):
            cur.execute(f"INSERT INTO guests (chat_id, name) VALUES ({db.ph()}, 'half')", (chat_id,))
            raise RuntimeError("disk")
        with patch.object(guest_ids, "_new_guest", broken), self.assertLogs(level="ERROR"):
            await self.set_in_for(self.msg("/sif Mohn", ADMIN_USER))
            db.add_dues_entry(CHAT_ID, None, None, "Zubin", "adjustment", 100, None, 1, "Admin")
            await rename.rename(CHAT_ID, "Mohn K", guest="Mohn", **WHO)
        self.assertEqual([r["name"] for r in guest_ids._rows("SELECT name FROM proxy_users")], ["Mohn K"])
        self.assertEqual(db.get_dues_balance(CHAT_ID, member_name="Zubin"), 100)
        self.assertEqual(_all(), [[], [], []])               # undone whole, not half
        guest_ids.build_all()
        self.assertEqual(guest_ids.compare(CHAT_ID)["problems"], [])
        self.assertEqual(set(_ids()), {"mohn", "mohn k", "zubin"})
        self.assertIn("mohn k", _on(rc))

    async def test_merged_accounts_and_double_spellings_are_followed(self):
        import identity_space
        from services import account_merge, principals
        await self._season()
        uid = identity_space.local_user_id(principals.get_or_create("email", "someone@example.com"))
        db.upsert_chat_member(CHAT_ID, uid, "Someone", None)
        identity_svc.link_identities(CHAT_ID, "Zubi", canonical_user_id=uid, **WHO)
        self.assertEqual(_guest(_ids()["zubi"])["member_user_id"], uid)
        await account_merge.merge(uid, A["id"], "Admin")
        self.assertEqual(_guest(_ids()["zubi"])["member_user_id"], A["id"])
        self.ok()
        await self.start_rc("G5")
        db.add_or_update_proxy_user(self.rc().id, "Mohn ", "in")      # as old entries can be
        self.assertIsNone(_guest(_ids()["mohn "])["merged_into_guest_id"])
        identity_svc.list_all_identities(CHAT_ID)
        ids = _ids()
        self.assertIn(True, [_guest(ids[a])["merged_into_guest_id"] == ids[b]
                             for a, b in (("mohn", "mohn "), ("mohn ", "mohn"))])
        self.ok()

    async def test_only_the_services_that_follow_change_who_a_name_is(self):
        import re
        writes = re.compile(r"db\.(merge_identity_link|upsert_identity_link|delete_identity_link|repoint_links|"
                            r"mark_link_renamed)\(|(INTO|UPDATE|DELETE FROM) (identity_links|proxy_users)\b")
        found = set()
        for folder, _, files in os.walk(os.path.join(ROOT, "rollCall")):
            for f in files:
                if f.endswith(".py"):
                    with open(os.path.join(folder, f), encoding="utf-8") as fh:
                        if writes.search(fh.read()):
                            found.add(f)
        self.assertEqual(found, {"db.py", "identity.py", "rename.py"})

    async def test_the_nightly_audit_checks_the_ids_and_names_nobody(self):
        import data_audit
        g1, *_ = await self._season()
        self.assertEqual(data_audit.run_chat(CHAT_ID, only=("guest_ids",)), {"guest_ids": []})
        _exec("DELETE FROM guest_games WHERE rollcall_id = ? AND name_key = 'mohn'", g1)
        found = "\n".join(data_audit.run_chat(CHAT_ID, only=("guest_ids",))["guest_ids"])
        self.assertIn(f"on game {g1} without an id", found)
        self.assertNotIn("mohn", found.lower())
        for t in TABLES:                             # a snapshot from before the ids is no fault
            _exec(f"DELETE FROM {t}")
        self.assertEqual(data_audit.run_chat(CHAT_ID, only=("guest_ids",)), {"guest_ids": []})

    async def test_a_wrong_id_is_caught(self):
        g1, *_ = await self._season()
        self.ok()
        ids = _ids()
        _exec("UPDATE guest_games SET guest_id = ? WHERE rollcall_id = ? AND name_key = 'mohn'", ids["zubin"], g1)
        problems = "\n".join(guest_ids.compare(CHAT_ID)["problems"])
        for what in ("Mohn: Played by name", "Mohn: Balance", "Zubin: Played by name"):
            self.assertIn(what, problems)
        _exec("DELETE FROM guest_games WHERE rollcall_id = ? AND name_key = 'mohn'", g1)
        _exec("DELETE FROM guest_names WHERE name_key = 'mohn'")
        self.assertIn("no id: Mohn", "\n".join(guest_ids.compare(CHAT_ID)["problems"]))

    async def test_a_screen_that_miscounts_is_caught(self):
        await self._season()
        real = db.get_completed_game_rows
        with patch.object(db, "get_completed_game_rows", lambda c: [r for r in real(c) if r["name"] != "Zubin"]):
            problems = "\n".join(guest_ids.compare(CHAT_ID)["problems"])
        self.assertRegex(problems, r"zubin: \d+ review says 0 games, 1 by id")

    async def test_the_screens_count_games_by_id(self):
        """Whose game it was is the id's to say, on every screen alike."""
        from services import review, stats
        g1, *_ = await self._season()
        year = review.today(CHAT_ID).year

        def shown(name):
            board = {e["display_name"]: e["sessions_attended"] for e in stats.leaderboard(CHAT_ID, limit=99)["entries"]}
            rev = {p["name"]: p["played"] for p in review.year_review(CHAT_ID, year)["people"]}
            card = stats.proxy_stats(CHAT_ID, name)
            return board.get(name), rev.get(name), card["sessions_attended"], card["best_streak"]
        self.assertEqual((shown("Mohn"), shown("Zubin")), ((4, 4, 4, 4), (1, 1, 1, 1)))
        _exec("UPDATE guest_games SET guest_id = ? WHERE rollcall_id = ? AND name_key = 'mohn'", _ids()["zubin"], g1)
        self.assertEqual((shown("Mohn"), shown("Zubin")), ((3, 3, 3, 3), (2, 2, 2, 2)))
        for t in TABLES:                             # no ids at all: by the name, as before
            _exec(f"DELETE FROM {t}")
        self.assertEqual((shown("Mohn"), shown("Zubin")), ((4, 4, 4, 4), (1, 1, 1, 1)))

    async def test_plus_one_is_not_a_person(self):
        """Its games count for the group; it is never ranked, celebrated or
        given a card, until somebody says who it was."""
        from services import badges, identity, review, stats
        before = stats.group_stats(CHAT_ID)["total_attendance_slots"]
        for i in range(10):
            await self._game(ins=[A], guests=["+1", "+2"], title=f"G{i}")
        await self._game(ins=[A, B], guests=["Mohn"], title="Last")
        year = review.today(CHAT_ID).year

        def everywhere():
            r = review.year_review(CHAT_ID, year)
            return "\n".join([str(stats.leaderboard(CHAT_ID)), str(stats.group_stats(CHAT_ID)),
                              str(r["people"]), str(r["every_game"]), str(r["longest_run"]), review.text(r, "Group"),
                              str(stats.period_summary(CHAT_ID)["top_attendees"]), str(identity.list_suggestions(CHAT_ID))])
        self.assertNotIn("+1", everywhere())
        g, r = stats.group_stats(CHAT_ID), review.year_review(CHAT_ID, year)
        self.assertEqual(g["total_attendance_slots"] - before, 33)              # every game's players still count
        self.assertEqual((r["turnouts"], [x["players"] for x in r["games"]]), (33, [3] * 11))
        self.assertEqual((g["real_participants"], g["proxy_participants"], r["players"]), (2, 1, 3))
        self.assertEqual([(p["name"], p["played"]) for p in r["unnamed"]], [("+1", 10), ("+2", 10)])
        self.assertEqual([(e["rank"], e["sessions_attended"]) for e in stats.leaderboard(CHAT_ID)["entries"]],
                         [(1, 11), (2, 1), (3, 1)])
        self.assertEqual(db.get_user_rank_in_chat(CHAT_ID, B["id"]), 3)
        self.assertEqual(badges.collect_badges(CHAT_ID, [(None, "+1"), (None, "+2")]), [])
        csv = stats.export_stats_csv(CHAT_ID).splitlines()
        self.assertEqual([line.split(",")[0] for line in csv[1:]], ["1", "2", "3", "", ""])      # in the file, unranked
        self.assertIsNone(stats.member_stats(CHAT_ID, proxy_name="+1"))
        get_mock_bot().send_message.reset_mock()
        await self.stats_command(self.msg("/stats +1", ADMIN_USER))
        self.assertIn("isn't one person", get_mock_bot().send_message.call_args.args[1])

        # Somebody says who one was: he is a player like any other.
        await rename.rename(CHAT_ID, "Tariq", guest="+1", **WHO)
        self.ok()
        self.assertIn("Tariq", everywhere())
        self.assertEqual(stats.group_stats(CHAT_ID)["proxy_participants"], 2)
        import data_audit
        self.assertEqual({k: v for k, v in data_audit.run_chat(CHAT_ID).items() if v}, {})

    async def test_an_accented_capital_is_the_same_guest(self):
        from services import review, stats
        await self._game(ins=[A], guests=["Émile"])
        rc = await self.start_rc("Next")
        db.add_or_update_proxy_user(rc.id, "émile", "in")
        rc._load_users_from_db()
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        board = [(e["display_name"], e["sessions_attended"]) for e in stats.leaderboard(CHAT_ID, limit=99)["entries"]]
        self.assertIn(("Émile", 2), board)
        self.assertEqual(len(board), 2, board)
        people = review.year_review(CHAT_ID, review.today(CHAT_ID).year)["people"]
        self.assertEqual([p["played"] for p in people if p["name"] == "Émile"], [2])
        for name in ("Émile", "émile"):
            card = stats.proxy_stats(CHAT_ID, name)
            self.assertEqual((card["sessions_attended"], card["best_streak"]), (2, 2))

    async def test_the_list_of_past_games_is_by_id_too(self):
        await self._game(ins=[A], title="G0")
        await self._game(ins=[B], guests=["émile"], title="G1")
        identity_svc.link_identities(CHAT_ID, "Émile", canonical_user_id=A["id"], **WHO)
        rows = {g["title"]: g["status"] for g in db.get_user_session_history(CHAT_ID, A["id"])}
        self.assertEqual(rows["G1"], "in")

    async def test_nothing_uncommitted_is_remembered(self):
        await self._season()
        guest_ids.who(CHAT_ID)
        with self.assertRaises(RuntimeError), db.transaction():
            _exec("DELETE FROM guest_games")
            _exec("UPDATE guest_names SET guest_id = ? WHERE name_key = 'mohn'", _ids()["zubin"])
            self.assertEqual(guest_ids.who(CHAT_ID).person(0, "mohn")["proxy_name"], "Zubin")
            raise RuntimeError
        self.assertEqual(guest_ids.who(CHAT_ID).person(0, "mohn")["proxy_name"], "Mohn")

    async def test_three_plus_ones_are_not_one_person_with_three_no_shows(self):
        await self.build()
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        ghost_svc.set_absent_limit(CHAT_ID, 99, 1, "Admin")            # /sif asks nothing first
        self.addCleanup(ghost_svc.set_absent_limit, CHAT_ID, 1, 1, "Admin")
        for i in range(3):
            g = await self._game(ins=[A], guests=["+1", "Mohn"], title=f"G{i}")
            r = ghost_svc.review_session(CHAT_ID, g, {"+1"})
            self.assertEqual(r["lines"], ["👻 +1 (via /sif)"])
        self.assertNotIn("+1", [x["name"] for x in ghost_svc.ghost_leaderboard(CHAT_ID)])
        mates = [t["name"] for t in db.get_top_teammates(CHAT_ID, A["id"], limit=50)]
        self.assertIn("Mohn", mates)
        self.assertNotIn("+1", mates)
        # Another "+1" turning up forgives nobody.
        g = await self._game(ins=[A], guests=["+1"], title="Next")
        ghost_svc.review_session(CHAT_ID, g, set())
        self.assertEqual(db.get_ghost_count_by_proxy_name(CHAT_ID, "+1"), 3)
        # Known after all: that one no-show is theirs, and only that one.
        await rename.rename(CHAT_ID, "Tariq", guest="+1", **WHO)
        self.assertEqual(data_audit.run_chat(CHAT_ID)["stats"], [])
        self.ok()

    async def test_no_shows_and_late_marks_follow_the_person(self):
        from services import late_arrivals, stats
        ghost_svc.set_absent_limit(CHAT_ID, 99, 1, "Admin")
        self.addCleanup(ghost_svc.set_absent_limit, CHAT_ID, 1, 1, "Admin")
        await self.build()
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        for name in ("Émile", "Emil"):
            g = await self._game(ins=[A], guests=[name], title=name)
            ghost_svc.review_session(CHAT_ID, g, {name})
            g = await self._game(ins=[A], guests=[name.lower() if name == "Émile" else name], title=name)
            late_arrivals.set_late(CHAT_ID, g, proxy_name=name, late=True, marked_by=1)

        def card(name):
            s = stats.proxy_stats(CHAT_ID, name)
            return s["ghost_count"], s["late_arrivals"]
        self.assertEqual((card("Émile"), card("émile"), card("Emil")), ((1, 1), (1, 1), (1, 1)))
        await rename.rename(CHAT_ID, "Emile", guest="Émile", **WHO)
        identity_svc.link_identities(CHAT_ID, "Emil", canonical_proxy_name="Emile", **WHO)
        self.assertEqual(card("Emile"), (2, 2))
        board = {x["name"]: x["ghost_count"] for x in ghost_svc.ghost_leaderboard(CHAT_ID)}
        self.assertEqual(board["Emile"], 2)
        self.assertNotIn("Emil", board)
        row = next(ln for ln in stats.export_stats_csv(CHAT_ID).splitlines() if ",Emile," in ln)
        self.assertEqual(row.split(",")[9], "2")               # the export said 0 for a merged name
        g = await self._game(ins=[A], guests=["Emile"], title="Came")
        ghost_svc.review_session(CHAT_ID, g, set())
        self.assertEqual(card("Emile")[0], 1)                   # forgiven, whichever name it sat under
        ghost_svc.clear_absent(CHAT_ID, 1, "Admin", proxy_name="Emile")
        self.assertEqual(card("Emile")[0], 0)
        self.assertEqual(data_audit.run_chat(CHAT_ID)["stats"], [])
        self.ok()

    async def _settled(self, guests, title, by=None):
        """A settled game of ₹300 a head; `by`: which member brought the guests."""
        await self.start_rc(title)
        await self.event_fee(self.msg("/event_fee 600", ADMIN_USER))
        await self.vote_in(A)
        for g in guests:
            await self.set_in_for(self.msg(f"/sif {g}", by or ADMIN_USER))
        g = self.rc().id
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        await dues_svc.close_game(CHAT_ID, subsidy=0, admin_uid=ADMIN_USER["id"], admin_name="Admin",
                                  target_rollcall_id=g)
        return g

    def _owes(self):
        return {b["member_name"]: b["balance"] for b in db.get_all_dues_balances(CHAT_ID, nonzero_only=True)}

    async def test_money_follows_the_person(self):
        await self.build()
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        await self._settled(["Émile"], "One")
        await self._settled(["émile"], "Two")
        await self._settled(["Emil"], "Three")
        rows = db.get_dues_entries(CHAT_ID, limit=1000)
        one = db.get_dues_balance(CHAT_ID, member_name="Emil")
        self.assertGreater(one, 0)
        self.assertEqual(db.get_dues_balance(CHAT_ID, member_name="ÉMILE"), 2 * one)   # was two people on SQLite
        self.assertEqual(len([n for n in self._owes() if n.casefold() == "émile"]), 1)
        await rename.rename(CHAT_ID, "Emile", guest="Émile", **WHO)
        identity_svc.link_identities(CHAT_ID, "Emil", canonical_proxy_name="Emile", **WHO)
        self.assertEqual(self._owes()["Emile"], 3 * one)
        self.assertEqual(db.get_dues_balance(CHAT_ID, member_name="emil"), 3 * one)
        self.assertEqual(sum(p["amount"] for p in dues_svc.payees(CHAT_ID, None, "Émile")), 3 * one)
        self.assertEqual(db.get_dues_entries(CHAT_ID, limit=1000), rows)       # not one row was edited
        # Paid under a name from before: it is their money.
        dues_svc.mark_paid(CHAT_ID, "émile", ADMIN_USER["id"], "Admin", is_admin=True)
        self.assertNotIn("Emile", self._owes())
        self.assertEqual(db.get_dues_entries(CHAT_ID, limit=1)[0]["member_name"], "Emile")
        # One game's penalty is theirs whichever name is picked, and only once.
        db.upsert_penalty_tier(CHAT_ID, "late", 5000, None, None, False)
        g = await self._game(ins=[A], guests=["Emile"], title="Four")
        dues_svc.charge_tier(CHAT_ID, g, "late", [{"member_name": "Émile", "_identity": "Émile"}],
                             ADMIN_USER["id"], "Admin")
        self.assertEqual([p["key"] for p in dues_svc.standing_penalties(CHAT_ID, g)],
                         [dues_svc.ledger_key(CHAT_ID, None, "Emil")])
        # Merged into a member: the member's from now on.
        identity_svc.link_identities(CHAT_ID, "Emile", canonical_user_id=B["id"], **WHO)
        self.assertNotIn("Emile", self._owes())
        self.assertGreaterEqual(db.get_dues_balance(CHAT_ID, user_id=B["id"]), 5000)
        self.assertEqual(data_audit.run_chat(CHAT_ID)["money"], [])
        self.ok()

    async def test_an_accented_name_is_merged_into_one_person_only(self):
        await self.build()
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        await self._game(ins=[A], guests=["Émile", "Pinto", "Quin"], title="One")
        await self._game(ins=[A], guests=["émile"], title="Two")
        identity_svc.link_identities(CHAT_ID, "Émile", canonical_proxy_name="Pinto", **WHO)
        identity_svc.link_identities(CHAT_ID, "émile", canonical_proxy_name="Quin", **WHO)   # changed their mind
        self.assertEqual([ln["canonical_proxy_name"] for ln in db.list_identity_links(CHAT_ID, status="linked")
                          if ln["alias_proxy_name"].casefold() == "émile"], ["Quin"])
        self.assertEqual({k: v for k, v in data_audit.run_chat(CHAT_ID).items() if v}, {})
        self.ok()
        identity_svc.unmerge_identity(CHAT_ID, "ÉMILE", **WHO)
        self.assertEqual(data_audit.run_chat(CHAT_ID)["stats"], [])
        self.ok()

    async def test_a_plus_one_that_owes_says_for_which_game(self):
        await self.build()
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        first = await self._settled(["+1"], "Turf", by=B)
        await self._settled(["+1"], "Box", by=C)
        row = next(b for b in db.get_all_dues_balances(CHAT_ID) if b["member_name"] == "+1")
        self.assertRegex(row["label"], r"^\+1 \(Turf, \d+ \w+ \+1 more\)$")
        # Two members brought them: neither is asked for the other's guest.
        self.assertIsNone(db.get_proxy_owner_uid(CHAT_ID, "+1", {first, first + 1}))
        self.assertEqual(db.get_proxy_owner_uid(CHAT_ID, "+1", {first}), B["id"])
        dues_svc.mark_paid(CHAT_ID, "+1", ADMIN_USER["id"], "Admin", amount=row["balance"] // 2, is_admin=True)
        row = next(b for b in db.get_all_dues_balances(CHAT_ID) if b["member_name"] == "+1")
        self.assertRegex(row["label"], r"^\+1 \(Box, \d+ \w+\)$")
        dues_svc.mark_paid(CHAT_ID, "+1", ADMIN_USER["id"], "Admin", is_admin=True)
        row = next(b for b in db.get_all_dues_balances(CHAT_ID) if b["member_name"] == "+1")
        self.assertEqual((row["balance"], row["label"]), (0, "+1"))
        self.assertEqual(data_audit.run_chat(CHAT_ID)["money"], [])
        self.ok()

    async def test_it_lists_what_it_cannot_know(self):
        await self._season()
        await self.start_rc("G5")
        await self.set_in_for(self.msg("/sif +1 mohans friend", ADMIN_USER))
        for note in ("K", "M"):
            await self.set_in_for(self.msg(f"/sif Quin {note}", ADMIN_USER))
            await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
            await self.start_rc("Later")
        guest_ids.build(CHAT_ID)
        u = guest_ids.unclear(CHAT_ID)
        self.assertEqual([(s["title"], s["note"]) for s in u["stand_ins"]],
                         [("G1", ""), ("G2", ""), ("G5", "mohans friend")])
        self.assertEqual(u["noted"], [("Quin", {"k": 1, "m": 1})])
        self.assertTrue(any({"Zubin", "Zubi"} == set(p) for p in u["alike"]), u["alike"])

    @unittest.skipIf((os.environ.get("DATABASE_URL") or "").startswith("postgres"), "reads SQLite snapshots")
    async def test_the_command_leaves_the_backup_alone(self):
        await self._season()
        import config
        tmp = tempfile.mkdtemp(prefix="guest_ids_test_")
        try:
            snap = os.path.join(tmp, "snap.db")
            with sqlite3.connect(config.DATABASE_URL.replace("sqlite:///", "")) as s, sqlite3.connect(snap) as d:
                s.backup(d)
            with open(snap, "rb") as fh:
                before = fh.read()
            r = await asyncio.to_thread(
                subprocess.run, [sys.executable, os.path.join(ROOT, "scripts", "guest_ids_check.py"), snap],
                capture_output=True, text=True, timeout=300,
                env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")})
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("Every number is the same with ids", r.stdout)
            self.assertIn("Who was this? (2)", r.stdout)
            with open(snap, "rb") as fh:
                self.assertEqual(fh.read(), before)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestRandomGuestLives(LegacyGroup):
    """Random renames, merges, splits, no-shows, late marks and money, every
    number compared after each step (GUEST_SEEDS=100 for a long run)."""

    async def life(self, seed):
        rnd = random.Random(seed)
        names = ["Mohn", "mohn", "Mohn ( Boss Friend )", "Zubin", "Zubi", "+1", "Quin", "Émile", "émile"]
        games, done = [], set()

        async def play():
            rc = await self.start_rc(f"G{len(games)}")
            for n in rnd.sample(names, rnd.randint(1, 4)):
                if n.casefold() not in {r["name"].casefold() for r in guest_ids._rows(
                        f"SELECT name FROM proxy_users WHERE rollcall_id = {db.ph()}", rc.id)}:
                    db.add_or_update_proxy_user(rc.id, n, rnd.choice(("in", "in", "in", "out", "maybe")))
            await self.vote_in(rnd.choice((A, B, C)))
            games.append(rc.id)
            rc._load_users_from_db()
            await self.end_roll_call(self.msg("/erc played", ADMIN_USER))

        def on(rc):
            return [r["name"] for r in guest_ids._rows(
                f"SELECT name FROM proxy_users WHERE rollcall_id = {db.ph()} AND status = 'in' ORDER BY name", rc)]

        def mark():
            rc = rnd.choice(games)
            for n in on(rc):
                if rnd.random() < .3:
                    db.add_ghost_event(rc, CHAT_ID, None, n, n)
                    db.increment_ghost_count(CHAT_ID, -1, n, proxy_name=n)
                elif rnd.random() < .3:
                    db.set_late_arrival(CHAT_ID, rc, "p" + n.lower(), None, n, 1)

        def remove():
            rc = rnd.choice(games)
            rows = guest_ids._rows(f"SELECT name FROM proxy_users WHERE rollcall_id = {db.ph()} ORDER BY name", rc)
            if rows:
                db.delete_user_by_name(rc, rnd.choice(rows)["name"])

        def money():
            rc = rnd.choice(games)
            for n in on(rc):
                db.add_dues_entry(CHAT_ID, rc, None, n, "game_fee", rnd.randint(100, 900), None, 1, "Admin")
            db.add_dues_entry(CHAT_ID, None, None, rnd.choice(names), "payment", -rnd.randint(1, 500), None, 1, "Admin")

        def merge():
            to = rnd.choice(({"canonical_user_id": C["id"]}, {"canonical_proxy_name": rnd.choice(names)}))
            identity_svc.link_identities(CHAT_ID, rnd.choice(names), **to, **WHO)

        def unmerge():
            identity_svc.unmerge_identity(CHAT_ID, rnd.choice(names), **WHO)

        async def renamed():
            await rename.rename(CHAT_ID, rnd.choice([*names, "Tariq", "Umar"]), guest=rnd.choice(names), **WHO)

        async def split():
            who = rnd.choice(names)
            rows = rename.games(CHAT_ID, who)["games"]
            picked = [g["rollcall_id"] for g in rnd.sample(rows, rnd.randint(1, len(rows)))] if rows else []
            await rename.split(CHAT_ID, who, rnd.choice([*names, "Vik"]), picked, **WHO)

        for _ in range(3):
            await play()
        for i in range(45):
            act = rnd.choice((play, mark, remove, money, money, merge, unmerge, renamed, renamed, split, split))
            try:
                r = act()
                if r is not None:
                    await r
                done.add(act.__name__)
            except (incorrectParameter, parameterMissing):
                pass
            before = _all()
            guest_ids.build(CHAT_ID)
            self.assertEqual(before, _all(), f"seed {seed} step {i} {act.__name__}: not filed as it happened")
            self.assertEqual(guest_ids.compare(CHAT_ID)["problems"], [], f"seed {seed} step {i} {act.__name__}")
        return done

    async def test_random_lives(self):
        done = set()
        for seed in range(int(os.environ.get("GUEST_SEEDS", "3"))):
            with self.subTest(seed=seed):
                done |= await self.life(seed)
        self.assertEqual(done, {"play", "mark", "remove", "money", "merge", "unmerge", "renamed", "split"})
