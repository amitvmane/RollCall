"""Renaming people (services/rename: /rename, Admin → Rename people) and the
Telegram buttons that open the web page on one game and its teams."""
import os
from types import SimpleNamespace
from unittest.mock import patch

import db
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


class TestWeb(_WebBase):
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
