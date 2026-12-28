"""Renaming people (services/rename: /rename, Admin → Rename people) and the
Telegram buttons that open the web page on one game and its teams."""
import os
from types import SimpleNamespace
from unittest.mock import patch

import db
from services import guest_ids
from helpers import ADMIN_USER, CHAT_ID, USERS
from mock_helpers import get_mock_bot
from rollcall_manager import manager
from services import proxy as proxy_svc
from services import rename as rename_svc
from services import stats as stats_svc
from services import teams as teams_svc
from services import voting as voting_svc
from test_dues_flow_2026_12_15 import _Base, _WebBase

A, B = USERS[0], USERS[1]
BY = {"admin_user_id": 1, "admin_name": "Boss"}


def _names(rc):
    return [u.name for u in rc.inList]


class TestMember(_Base):
    def setUp(self):
        super().setUp()
        for u in (A, B):
            db.upsert_chat_member(CHAT_ID, u["id"], u["first_name"], u["username"])

    async def _rename(self, new, u=A):
        return await rename_svc.rename(CHAT_ID, new, user_id=u["id"], **BY)

    async def test_the_open_list_and_every_later_vote_use_the_new_name(self):
        rc = await self.start_rc("Sunday")
        await self.vote_in(A)
        await self._rename("Amit K")
        self.assertEqual(_names(rc), ["Amit K"])
        await voting_svc.vote_out(CHAT_ID, A["id"], A["first_name"], A["username"])
        self.assertEqual([u.name for u in rc.outList], ["Amit K"])
        self.assertEqual([u["first_name"] for u in db.get_all_users(rc.id)], ["Amit K"])

    async def test_their_telegram_name_never_comes_back_by_itself(self):
        await self._rename("Amit K")
        self.assertEqual(db.upsert_chat_member(CHAT_ID, A["id"], "New TG Name", "newhandle"), "Amit K")
        info = db.get_member_display_info(CHAT_ID, A["id"])
        self.assertEqual((info["first_name"], info["username"]), ("Amit K", "newhandle"))
        # A caller handing back the shown name doesn't lose the account's own.
        db.upsert_chat_member(CHAT_ID, A["id"], "Amit K", "newhandle")
        done = await self._rename(None)
        self.assertEqual((done["old"], done["new"]), ("Amit K", "New TG Name"))
        self.assertEqual(db.upsert_chat_member(CHAT_ID, A["id"], "Third", None), "Third")
        await self._rename("Amit K")
        self.assertEqual((await self._rename(None))["new"], "Third")

    async def test_past_games_follow_and_the_ledger_is_untouched(self):
        await self._ended_game("Old", None, [A, B])
        db.add_dues_entry(CHAT_ID, None, A["id"], A["first_name"], "adjustment", 50, "x", 1, "Boss")
        with db._cursor() as c:
            c.execute("SELECT * FROM dues_entries")
            before = [tuple(r) for r in c.fetchall()]
        await self._rename("Amit K")
        board = [r["display_name"] for r in db.get_leaderboard_by_attendance(CHAT_ID)]
        self.assertIn("Amit K", board)
        self.assertNotIn(A["first_name"], board)
        row = next(r for r in db.get_all_dues_balances(CHAT_ID) if r["user_id"] == A["id"])
        self.assertEqual((row["member_name"], row["balance"]), ("Amit K", 50))
        with db._cursor() as c:
            c.execute("SELECT * FROM dues_entries")
            self.assertEqual([tuple(r) for r in c.fetchall()], before)

    async def test_only_this_group(self):
        db.upsert_chat_member(CHAT_ID - 1, A["id"], A["first_name"], A["username"])
        await self._rename("Amit K")
        self.assertEqual(db.get_member_display_info(CHAT_ID - 1, A["id"])["first_name"], A["first_name"])

    async def test_refused_names_change_nothing(self):
        for bad in ("", "x" * 41, "see http://a.co", "/erc"):
            with self.assertRaises(Exception):
                await self._rename(bad)
        self.assertEqual(db.get_member_display_info(CHAT_ID, A["id"])["first_name"], A["first_name"])


class TestGuest(_Base):
    async def _add(self, name):
        return await proxy_svc.set_in_for(CHAT_ID, 1, "Boss", name)

    async def _rename(self, old, new):
        return await rename_svc.rename(CHAT_ID, new, guest=old, **BY)

    async def _played(self, *names):
        await self.start_rc("Old")
        for n in names:
            await self._add(n)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))

    async def test_history_list_and_typing_the_old_name_are_one_person(self):
        await self._played("Mohn")
        rc = await self.start_rc("New")
        await self._add("Mohn")
        await self._rename("mohn", "Mohan")
        self.assertEqual(_names(rc), ["Mohan"])
        self.assertEqual(rc.get_proxy_owner("Mohan"), 1)
        with self.assertRaises(Exception):          # already IN — not a second entry
            await self._add("Mohn")
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        rows = [r for r in db.get_leaderboard_by_attendance(CHAT_ID) if "moh" in r["display_name"].lower()]
        self.assertEqual([r["display_name"] for r in rows], ["Mohan"])
        nxt = await self.start_rc("Next")
        await self._add("MOHN")
        self.assertEqual(_names(nxt), ["Mohan"])

    async def test_renamed_twice_and_back(self):
        await self._played("Mohn")
        for old, new in (("Mohn", "Mohan"), ("Mohan", "Mohan K"), ("Mohan K", "Mohn"), ("Mohn", "mohn")):
            done = await self._rename(old, new)
            self.assertEqual((done["old"], done["new"]), (old, new))
        from services import identity
        people = [i["display_name"] for i in identity.list_all_identities(CHAT_ID)
                  if i["kind"] == "proxy" and not i["merged_into"]]
        self.assertEqual(people, ["mohn"])

    async def test_money_and_no_shows_follow_under_the_new_name(self):
        await self._played("Mohn")
        db.add_dues_entry(CHAT_ID, None, None, "Mohn", "adjustment", 70, "x", 1, "Boss")
        db.increment_ghost_count(CHAT_ID, -1, "Mohn", proxy_name="Mohn")
        await self._rename("Mohn", "Mohan")
        self.assertEqual([(r["member_name"], r["balance"]) for r in db.get_all_dues_balances(CHAT_ID)],
                         [("Mohan", 70)])
        self.assertEqual(db.get_dues_balance(CHAT_ID, member_name="Mohan"), 70)
        self.assertEqual([r["user_name"] for r in db.get_ghost_leaderboard(CHAT_ID)], ["Mohan"])

    async def test_a_name_someone_else_has_is_refused(self):
        await self._played("Mohn", "Ravi")
        with self.assertRaisesRegex(Exception, "already a guest"):
            await self._rename("Mohn", "ravi")

    async def test_their_place_on_the_team_sheet_stays(self):
        rc = await self.start_rc("Teams")
        teams_svc.set_enabled(CHAT_ID, True, 1, "Boss")
        for n in ("Mohn", "B", "C", "D"):
            await self._add(n)
        async with manager.get_chat_write_lock(CHAT_ID):
            teams_svc.form(rc, 2, "Boss", actor_id=1)
            teams_svc.publish(rc, True, "Boss", actor_id=1)
        where = {r["who_key"]: r["team_no"] for r in db.get_team_rows(rc.id)}
        await self._rename("Mohn", "Mohan")
        now = {r["who_key"]: r["team_no"] for r in db.get_team_rows(rc.id)}
        self.assertEqual(now.pop("pmohan"), where.pop("pmohn"))
        self.assertEqual(now, where)
        with db._cursor() as c:
            c.execute(f"SELECT sheet FROM rollcall_team_versions WHERE rollcall_id = {db.ph()}", (rc.id,))
            sheet = c.fetchone()[0]
        self.assertIn('"pmohan"', sheet)
        self.assertNotIn("ohn", sheet.replace("ohan", ""))


class TestCommand(_Base):
    def setUp(self):
        super().setUp()
        for u in (A, B):
            db.upsert_chat_member(CHAT_ID, u["id"], u["first_name"], u["username"])

    async def _cmd(self, text, reply_to=None):
        from handlers.admin import rename_user
        m = self.msg(text, ADMIN_USER)
        m.entities = []
        m.reply_to_message = reply_to
        await rename_user(m)

    def _shown(self, u):
        return db.get_member_display_info(CHAT_ID, u["id"])["first_name"]

    async def test_every_way_to_say_who(self):
        await self._cmd(f"/rename @{A['username']} Amit K")
        self.assertEqual(self._shown(A), "Amit K")
        await self._cmd("/rename Amit K = Amit Mane")
        self.assertEqual(self._shown(A), "Amit Mane")
        who = SimpleNamespace(from_user=SimpleNamespace(id=B["id"], is_bot=False), content_type="text")
        await self._cmd("/rename Big B", reply_to=who)
        self.assertEqual(self._shown(B), "Big B")
        await self._cmd(f"/rename @{A['username']} off")
        self.assertEqual(self._shown(A), A["first_name"])

    async def test_a_name_two_people_share_is_never_a_guess(self):
        db.upsert_chat_member(CHAT_ID, B["id"], A["first_name"], B["username"])
        await self._cmd(f"/rename {A['first_name']} = Someone")
        self.assertEqual((self._shown(A), self._shown(B)), (A["first_name"], A["first_name"]))


class TestSplit(_Base):
    """A guest renamed while meant as someone else (2026-12-27): the old
    guest's whole history went to the new name. split gives it back by game."""
    OLD, NEW = "Mohn", "Mohn (friend)"

    async def _game(self, *guests, no_show=None, late=None, end=True):
        from services import ghost, late_arrivals
        rc = await self.start_rc("Turf")
        rc.event_fee = "300"
        rc.save()
        for u in (A, B):
            await self.vote_in(u)
        for g in guests:
            await proxy_svc.set_in_for(CHAT_ID, 1, "Boss", g)
        i = rc.id
        if end:
            await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        if no_show:
            ghost.apply_marking(CHAT_ID, i, {no_show}, ghost.candidates(i))
        if late:
            late_arrivals.set_late(CHAT_ID, i, proxy_name=late, late=True, marked_by=1)
        return i

    def _card(self, name):
        s = stats_svc.proxy_stats(CHAT_ID, name)
        return s["sessions_attended"], s["ghost_count"], s["late_arrivals"]

    def _clean(self):
        import data_audit
        self.assertEqual({k: v for k, v in data_audit.run_chat(CHAT_ID).items() if v}, {})

    async def _split(self, guest, other, ids):
        return await rename_svc.split(CHAT_ID, guest, other, ids, **BY)

    async def test_renamed_after_the_game_then_given_back(self):
        first, second = await self._game(self.OLD, late=self.OLD), await self._game(self.OLD, no_show=self.OLD)
        last = await self._game(self.OLD)
        done = await rename_svc.rename(CHAT_ID, self.NEW, guest=self.OLD, **BY)
        self.assertEqual(done["past_games"], 3)
        self.assertEqual(self._card(self.NEW), (2, 1, 1))
        self.assertEqual([g["rollcall_id"] for g in rename_svc.games(CHAT_ID, self.NEW)["games"]],
                         [last, second, first])
        await self._split(self.NEW, self.OLD, [first, second])       # the old name again
        self.assertEqual((self._card(self.OLD), self._card(self.NEW)), ((1, 1, 1), (1, 0, 0)))
        self._clean()
        rc = await self.start_rc("Next")
        for n in (self.OLD, self.NEW):
            await proxy_svc.set_in_for(CHAT_ID, 1, "Boss", n)
        self.assertEqual(_names(rc), [self.OLD, self.NEW])           # two people from now on

    async def test_renamed_while_open_comes_out_the_same(self):
        first = await self._game(self.OLD)
        await self._game(self.OLD, end=False)
        await rename_svc.rename(CHAT_ID, self.NEW, guest=self.OLD, **BY)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        await self._split(self.NEW, self.OLD, [first])
        self.assertEqual((self._card(self.OLD)[0], self._card(self.NEW)[0]), (1, 1))
        self._clean()

    async def _plus_one(self, end=True):
        rc = await self.start_rc("Turf")
        await self.vote_in(A)
        with patch.object(proxy_svc, "_check_guest_name"):    # as older builds took it
            await self.set_in_for(self.msg("/sif +1 mohn", ADMIN_USER))    # "+1", comment "mohn"
        if end:
            await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        return rc

    async def test_naming_a_plus_one_names_that_game_only(self):
        await self._game(self.OLD)
        await self._plus_one()
        for open_now in (True, False):
            name = f"{self.NEW} {open_now}"
            await self._plus_one(end=not open_now)
            done = await rename_svc.rename(CHAT_ID, name, guest="+1", **BY)
            self.assertEqual((done["old"], done["only_game"]), ("+1", "Turf"))
            if open_now:
                self.assertIn(name, _names(manager.get_rollcalls(CHAT_ID)[0]))
                await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
            self.assertEqual((self._card(name)[0], self._card("+1")[0], self._card(self.OLD)[0]), (1, 1, 1))
        self.assertIn("+1", _names(await self._plus_one(end=False)))    # the next one is someone else
        self._clean()

    async def test_a_plus_one_renamed_by_the_older_build_is_repaired(self):
        old = (await self._plus_one()).id
        await self._plus_one()
        db.merge_identity_link(CHAT_ID, "+1", canonical_proxy_name=self.NEW, created_by=1, created_by_name="Boss")
        db.mark_link_renamed(CHAT_ID, "+1")
        guest_ids.build(CHAT_ID)                                        # as at every start
        self.assertEqual(self._card(self.NEW)[0], 2)                    # everyone's +1 on one person
        self.assertIn("+1", _names(await self._plus_one(end=False)))
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        ids = [g["rollcall_id"] for g in rename_svc.games(CHAT_ID, self.NEW)["games"]]
        await self._split(self.NEW, "+1", [ids[0], old])
        self.assertEqual((self._card(self.NEW)[0], self._card("+1")[0]), (1, 2))
        self._clean()

    async def test_the_yearly_review_is_the_same_as_if_it_never_happened(self):
        from services import review
        now = review.today(CHAT_ID)

        def year():
            r = review.year_review(CHAT_ID, now.year, now)
            return sorted((p["name"], p["played"], p["voted"]) for p in r["people"] + r["unnamed"]), r["games"]
        await self._game(self.OLD)
        plus = [(await self._plus_one()).id for _ in range(3)]
        before, games = year()
        self.assertIn(("+1", 3, 3), before)
        db.merge_identity_link(CHAT_ID, "+1", canonical_proxy_name=self.NEW, created_by=1, created_by_name="Boss")
        db.mark_link_renamed(CHAT_ID, "+1")
        from services import guest_ids
        guest_ids.build_all()                                           # as this build does when it starts
        self.assertIn((self.NEW, 3, 3), year()[0])                      # what the older build did
        await self._split(self.NEW, "+1", plus[:2])
        want = sorted([p for p in before if p[0] != "+1"] + [("+1", 2, 2), (self.NEW, 1, 1)])
        self.assertEqual(year(), (want, games))                         # nobody else moved
        with db._cursor() as c:
            c.execute("SELECT admin_name, target_name, details FROM admin_actions "
                      "WHERE action_type = 'split_guest' ORDER BY id DESC LIMIT 1")
            self.assertEqual(tuple(c.fetchone()), (
                "Boss", self.NEW, f"+1: 2 games ({plus[0]}, {plus[1]}). Re-filed +1 → {self.NEW}: {plus[2]}"))
        self._clean()

    async def test_only_the_open_rollcall(self):
        await self._game(self.OLD)
        i = await self._game(self.OLD, end=False)
        await self._split(self.OLD, self.NEW, [i])
        self.assertEqual(_names(manager.get_rollcalls(CHAT_ID)[0])[-1], self.NEW)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        self.assertEqual((self._card(self.OLD)[0], self._card(self.NEW)[0]), (1, 1))
        self._clean()

    async def test_the_money_of_those_games_moves_and_no_row_is_edited(self):
        from services import dues
        dues.enable(CHAT_ID)
        if not any(t["name"] == "ditch" for t in db.get_penalty_tiers(CHAT_ID)):
            dues.add_penalty_tier(CHAT_ID, "ditch", 200, "", 1, "Boss")
        db.upsert_chat_member(CHAT_ID, A["id"], A["first_name"], A["username"])
        first, last = await self._game(self.OLD), await self._game(self.OLD)
        for i in (first, last):
            dues.save_penalties(CHAT_ID, i, [({"_identity": self.OLD, "member_name": self.OLD}, "ditch")], 1, "Boss")
            await dues.close_game(CHAT_ID, 0, 1, "Boss", target_rollcall_id=i)
        dues.set_collector(CHAT_ID, "", True, 1, "Boss", rollcall_id=last, known_identity=A["id"])
        dues.mark_paid(CHAT_ID, self.OLD, 1, "Boss", amount=250, is_admin=True, known_identity=self.OLD,
                       receiver=A["id"])
        with db._cursor() as c:
            c.execute("SELECT * FROM dues_entries ORDER BY id")
            before = [tuple(r) for r in c.fetchall()]
        total = db.get_dues_balance(CHAT_ID, member_name=self.OLD)
        fund = db.get_fund_balance(CHAT_ID)
        done = await self._split(self.OLD, self.NEW, [last])
        with db._cursor() as c:
            c.execute("SELECT * FROM dues_entries ORDER BY id")
            self.assertEqual([tuple(r) for r in c.fetchall()][:len(before)], before)
        self.assertEqual(done["guest_balance"] + done["other_balance"], total)
        owed = sum(e["amount"] for e in db.get_dues_entries_for_rollcall(last) if e["member_name"] == self.NEW)
        self.assertEqual(done["other_balance"], owed)
        self.assertNotEqual(owed, 0)
        self.assertEqual(db.get_fund_balance(CHAT_ID), fund)
        self.assertEqual([p["member_name"] for p in dues.standing_penalties(CHAT_ID, last)], [self.NEW])
        self._clean()

    async def test_refused_and_nothing_changes(self):
        first, last = await self._game(self.OLD, "Ravi"), await self._game(self.OLD)
        for other, ids in ((self.OLD, [first]), ("Ravi", [first]), ("X", []), ("X", [999999]),
                           ("X", [first, last]), ("a/b", [first])):
            with self.assertRaises(Exception, msg=str((other, ids))):
                await self._split(self.OLD, other, ids)
        self.assertEqual((self._card(self.OLD)[0], self._card("Ravi")[0]), (2, 1))
        await self._split(self.OLD, "Ravi", [last])                   # an existing guest is fine
        self.assertEqual((self._card(self.OLD)[0], self._card("Ravi")[0]), (1, 2))


class TestWeb(_WebBase):
    async def test_split_from_the_web_admins_only(self):
        ids = []
        for t in ("One", "Two"):
            rc = await self.start_rc(t)
            await proxy_svc.set_in_for(CHAT_ID, 1, "Boss", "Mohn")
            ids.append(rc.id)
            await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        url = f"/api/v1/web/group/{self.gt}/identities"
        body = {"guest": "Mohn", "other": "Mohn K", "rollcall_ids": ids[:1], "id_token": self._tok()}
        hdr = {"X-Identity-Token": self._tok()}
        with patch("api.routes.web.check_web_admin_live", return_value=False):
            self.assertEqual(self.client.get(f"{url}/games?guest=Mohn", headers=hdr).status_code, 403)
            self.assertEqual(self.client.post(f"{url}/split", json=body).status_code, 403)
        with patch("api.routes.web.check_web_admin_live", return_value=True):
            r = self.client.get(f"{url}/games?guest=Mohn", headers=hdr).json()
            self.assertEqual([g["title"] for g in r["games"]], ["Two", "One"])
            r = self.client.post(f"{url}/split", json=body)
            self.assertEqual((r.status_code, r.json()["moved"]), (200, 1), r.text)
        self.assertEqual(stats_svc.proxy_stats(CHAT_ID, "Mohn K")["sessions_attended"], 1)

    def _post(self, body, uid=None):
        return self.client.post(f"/api/v1/web/group/{self.gt}/identities/rename",
                                json={**body, "id_token": self._tok(uid)})

    async def test_admins_only_and_listed_with_their_own_name(self):
        db.upsert_chat_member(CHAT_ID, A["id"], A["first_name"], A["username"])
        with patch("api.routes.web.check_web_admin_live", return_value=False):
            self.assertEqual(self._post({"user_id": A["id"], "new_name": "X"}, A["id"]).status_code, 403)
        with patch("api.routes.web.check_web_admin_live", return_value=True):
            r = self._post({"user_id": A["id"], "new_name": "Amit K"})
            self.assertEqual((r.status_code, r.json()["new"]), (200, "Amit K"), r.text)
            rows = self.client.get(f"/api/v1/web/group/{self.gt}/identities",
                                   headers={"X-Identity-Token": self._tok()}).json()["identities"]
            mine = next(i for i in rows if i["user_id"] == A["id"])
            self.assertEqual((mine["display_name"], mine["account_name"]), ("Amit K", A["first_name"]))
            self.assertEqual(self._post({"user_id": 999, "new_name": "X"}).status_code // 100, 4)
        from services import activity
        self.assertIn(f"renamed {A['first_name']} to Amit K", " ".join(x["text"] for x in activity.feed(CHAT_ID)))


class TestButtonsOpenTheRightPlace(_Base):
    async def test_vote_and_team_buttons_name_the_game(self):
        from handlers.lifecycle import _group_web_url
        from handlers.teams import _web_url
        await self.start_rc("First")
        rc = await self.start_rc("Second")
        db.get_or_create_chat(CHAT_ID)
        from services.web import get_group_web_token
        get_group_web_token(CHAT_ID)
        with patch.dict(os.environ, {"WEB_BASE_URL": "https://x.test"}):
            self.assertTrue(_group_web_url(CHAT_ID, rc.id).endswith(f"?rc={rc.id}"))
            self.assertTrue(_web_url(CHAT_ID, rc.id).endswith(f"?rc={rc.id}&go=teams"))
            self.assertNotIn("?", _group_web_url(CHAT_ID))
