"""Two members with one first name are told apart on every list people read
— /stats top, the group card, the no-show board, balances — as
"Amit (amit_k)", never an @tag; nobody on /stats top is tagged at all."""
import db
from helpers import IntegrationBase, ADMIN_USER, CHAT_ID
from services import ghost as ghost_svc, stats as stats_svc
from utils.names import label_namesakes

AMIT1 = {"id": 601, "first_name": "Amit", "last_name": None, "username": "amit_k"}
AMIT2 = {"id": 602, "first_name": "AMIT", "last_name": None, "username": "amit_p"}
SOLO = {"id": 603, "first_name": "Ravi", "last_name": None, "username": "ravi"}


def _rule(rows):
    return label_namesakes(rows, name=lambda r: r["n"], is_guest=lambda r: r.get("g", False),
                           username=lambda r: r.get("u"), guest_mark=" (guest)")


class TestRule(IntegrationBase):

    def test_rule(self):
        self.assertEqual(_rule([{"n": "Amit", "u": "a"}, {"n": "amit", "u": None}, {"n": "Bob", "u": "b"}]),
                         ["Amit (a)", "amit", "Bob"])
        self.assertEqual(_rule([{"n": "Amit"}, {"n": "Amit"}, {"n": "Amit", "g": True}]),
                         ["Amit (1)", "Amit (2)", "Amit (guest)"])
        self.assertEqual(_rule([{"n": "Solo", "u": "s"}]), ["Solo"], "a unique name is left alone")


class TestLists(IntegrationBase):

    async def _games(self):
        for _ in range(2):
            await self.start_rc("Sunday")
            for u in (AMIT1, AMIT2, SOLO):
                await self.vote_in(u)
            await self.end_roll_call(self.msg("/erc played", ADMIN_USER))

    async def test_stats_top_names_without_tags(self):
        await self._games()
        from handlers.stats import _fmt_leaderboard
        text = _fmt_leaderboard(stats_svc.leaderboard(CHAT_ID))
        self.assertNotIn("@", text)
        self.assertIn("Amit (amit\\_k)", text)
        self.assertIn("AMIT (amit\\_p)", text)
        self.assertIn("Ravi", text)
        self.assertNotIn("Ravi (", text)

    async def test_group_card_and_no_show_board(self):
        await self._games()
        names = {e["name"] for e in stats_svc.group_stats(CHAT_ID)["top_attendees"]}
        self.assertTrue({"Amit (amit_k)", "AMIT (amit_p)", "Ravi"} <= names, names)
        with db._cursor() as cur:
            cur.execute(f"SELECT MAX(id) FROM rollcalls WHERE chat_id = {db.ph()}", (CHAT_ID,))
            row = cur.fetchone()
            rc = list(row.values())[0] if isinstance(row, dict) else row[0]
        for u in (AMIT1, AMIT2):
            db.add_ghost_event(rc, CHAT_ID, user_id=u["id"], user_name=u["first_name"])
            db.increment_ghost_count(CHAT_ID, u["id"], u["first_name"])
        board = {e["name"] for e in ghost_svc.ghost_leaderboard(CHAT_ID)}
        self.assertEqual(board, {"Amit (amit_k)", "AMIT (amit_p)"})

    def test_balances_carry_a_label_and_keep_the_name(self):
        for u in (AMIT1, AMIT2):
            db.upsert_chat_member(CHAT_ID, u["id"], u["first_name"], u["username"])
            db.add_dues_entry(CHAT_ID, None, u["id"], u["first_name"], "charge", 100, "test",
                              ADMIN_USER["id"], "Admin")
        rows = {r["user_id"]: r for r in db.get_all_dues_balances(CHAT_ID)}
        self.assertEqual(rows[601]["label"], "Amit (amit_k)")
        self.assertEqual(rows[602]["label"], "AMIT (amit_p)")
        self.assertEqual({rows[601]["member_name"], rows[602]["member_name"]}, {"Amit", "AMIT"})

    async def test_web_no_show_card_marks_a_guest_sharing_a_members_name(self):
        """A member with no username and a guest of the same name: the web
        Stats card's no-show list had both as "Neha". The guest says so; its
        proxy_name stays exact (the card opens their stats by it)."""
        neha = {"id": 604, "first_name": "Neha", "last_name": None, "username": None}
        await self.start_rc("Sunday")
        await self.vote_in(neha)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        with db._cursor() as cur:
            cur.execute(f"SELECT MAX(id) FROM rollcalls WHERE chat_id = {db.ph()}", (CHAT_ID,))
            row = cur.fetchone()
            rc = list(row.values())[0] if isinstance(row, dict) else row[0]
        db.add_ghost_event(rc, CHAT_ID, user_id=604, user_name="Neha")
        db.increment_ghost_count(CHAT_ID, 604, "Neha")
        db.add_ghost_event(rc, CHAT_ID, None, user_name="Neha", proxy_name="Neha")
        db.increment_ghost_count(CHAT_ID, -1, "Neha", proxy_name="Neha")
        board = {(e["name"], e["proxy_name"]) for e in stats_svc.group_stats(CHAT_ID)["ghost_leaderboard"]}
        self.assertEqual(board, {("Neha", None), ("Neha (guest)", "Neha")})
        # The guest's row opens the guest's stats (by name), not user -1.
        guest = next(e for e in stats_svc.group_stats(CHAT_ID)["ghost_leaderboard"] if e["proxy_name"])
        self.assertIsNone(guest["user_id"])
        # Telegram's board marks the guest "(via /sif)" from is_proxy.
        tg = {(e["name"], e["is_proxy"], e["user_id"]) for e in ghost_svc.ghost_leaderboard(CHAT_ID)}
        self.assertEqual(tg, {("Neha", False, 604), ("Neha", True, None)})
