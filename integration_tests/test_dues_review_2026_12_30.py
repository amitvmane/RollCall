"""Review of dues game by game (owner, 2026-12-30): taps that cross another
payment, QR codes on a page that is out of date, addresses never cut short."""
import os
from unittest.mock import patch

import db
from helpers import ADMIN_USER, CHAT_ID
from services import dues as dues_svc
from services import my_dues as mine
from test_dues_game_by_game_2026_12_30 import A, B, C, _Base

TOKEN = "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"


class TestIvePaid(_Base):

    async def test_an_admin_marks_it_while_the_tap_waits(self):
        """The money was for this game: it must not go to an older one."""
        one = await self.settle("One", "300", [A, B, C])
        two = await self.settle("Two", "600", [B, C])
        mid = self.post(two)
        await self.tap(f"duespay:paid:{two}", user=B, mid=mid)
        real = self.pay.manager.get_chat_write_lock

        def lock(cid):
            if db.get_dues_balance(CHAT_ID, user_id=B["id"]) == 400:
                dues_svc.mark_paid(CHAT_ID, "", 1, "Admin", is_admin=True, known_identity=B["id"], game=two)
            return real(cid)
        with patch.object(self.pay.manager, "get_chat_write_lock", lock):
            await self.tap(f"duespay:paid:{two}", user=B, mid=mid)
        self.assertEqual({g["rollcall_id"]: g["amount"] for g in mine.games(CHAT_ID, B["id"])}, {one: 100})
        self.assertIn("Not recorded", self.alert())
        self.audit()

    async def test_an_address_is_shown_whole_or_not_at_all(self):
        long = "averylongcollectorname.sportsclub"
        for i in range(4):
            rc = await self.settle(f"Game {i}", "300", [A, B, C], upi=f"{long}{i}@okhdfcbank")
        mid = self.post(rc)
        for what in ("me", "paid"):
            await self.tap(f"duespay:{what}:{rc}", user=B, mid=mid)
            said = self.alert()
            self.assertLessEqual(len(said), 200)
            to = [line for line in said.split("\n") if "→" in line]
            self.assertTrue(to or "/my_dues" in said, said)
            for line in to:
                self.assertRegex(line, r"\d@okhdfcbank$", said)
        self.assertIn("once more", said)

    async def test_past_dues_stay_open_while_someone_works_in_them(self):
        import live_sync
        one = await self.settle("One", "300", [A, B, C])
        two = await self.settle("Two", "600", [B, C])
        mid = self.post(two)
        await self.tap(f"pay_game:{two}:{one}", mid=mid)
        session = self.pay._sessions[(CHAT_ID, mid)]
        session.past_at -= 600
        await self.tap(self.button("pay_pick:"), mid=mid)
        await self.tap(self.button("pay_full:"), mid=mid)
        await live_sync.sync_chat(CHAT_ID)
        self.assertEqual(session.old, one)
        session.past_at -= 600
        await live_sync.sync_chat(CHAT_ID)
        self.assertIsNone(session.old)


class TestTellingGamesApart(_Base):

    async def test_two_games_of_one_name_on_one_day(self):
        one = await self.settle("Turf", "300", [A, B, C])
        self.assertRegex(mine.games(CHAT_ID, B["id"])[0]["on"], r"^Turf on \d+ \w+$")
        two = await self.settle("turf", "600", [B, C])
        names = {g["rollcall_id"]: g["on"] for g in mine.games(CHAT_ID, B["id"])}
        self.assertRegex(names[one], r"^Turf on \d+ \w+ \(1\)$")
        self.assertRegex(names[two], r"^turf on \d+ \w+ \(2\)$")
        with db._cursor(commit=True) as cur:            # both have a time: say it
            for rc, at in ((one, "2026-12-12T07:00:00"), (two, "2026-12-12T19:30:00")):
                cur.execute(f"UPDATE rollcalls SET finalize_date = {'%s' if db.db_type == 'postgresql' else '?'}"
                            f" WHERE id = {rc}", (at,))
        names = {g["rollcall_id"]: g["on"] for g in mine.games(CHAT_ID, B["id"])}
        self.assertEqual(names, {one: "Turf on 12 Dec, 7:00 AM", two: "turf on 12 Dec, 7:30 PM"})
        self.assertIn("Game share, Turf on 12 Dec, 7:00 AM", [dues_svc.entry_text(e, CHAT_ID)
                      for e in db.get_dues_entries(CHAT_ID, user_id=B["id"])])
        await self.dm(f"l:{CHAT_ID}")
        self.assertIn("Turf on 12 Dec, 7:00 AM", self.screen()[0])

    async def test_other_dues_are_not_called_a_game(self):
        dues_svc.adjust_dues(CHAT_ID, C["first_name"], 75, "old", 1, "Admin", known_identity=C["id"])
        rc = await self.settle("New", "200", [A, B])
        mid = self.post(rc)
        await self.tap(f"pay_game:{rc}:0", mid=mid)
        self.assertNotIn("this game", self.screen()[0])
        await self.tap(self.button("pay_pick:"), mid=mid)
        self.assertIn("owes ₹75 in other dues", self.screen()[0])
        await self.tap(self.button("pay_full:"), mid=mid)
        self.assertNotIn("this game", self.screen()[0])


class TestWeb(_Base):

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from fastapi.testclient import TestClient
        from api.main import app
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": TOKEN}))
        self.web = TestClient(app)
        self.base = f"/api/v1/web/group/{db.get_or_create_chat(CHAT_ID)['group_web_token']}/dues"

    def head(self, u):
        from api.identity import issue_identity_token
        return {"X-Identity-Token": issue_identity_token(u["id"]), "X-Money-Decimals": "2"}

    def qr(self, u, **q):
        tok = self.web.get(f"{self.base}/qr-token", headers=self.head(u)).json()["token"]
        with patch("utils.card_gen.qr_png", wraps=__import__("utils.card_gen", fromlist=["x"]).qr_png) as png:
            r = self.web.get(f"{self.base}/qr", params={"id_token": tok, **q})
        return r.status_code, png.call_args.args[0] if png.call_args else None

    async def test_a_qr_never_pays_somebody_else(self):
        one = await self.settle("One", "300", [A, B, C], upi="amit@okaxis")
        await self.settle("Two", "600", [C, B], upi="cee@okaxis")
        self.assertEqual(self.qr(B, amount=100, payee=0, game=one), (200, "amit@okaxis"))
        dues_svc.mark_paid(CHAT_ID, "", 1, "Admin", is_admin=True, known_identity=B["id"], game=one)
        # The page still shows game One: its picture must not turn into Two's.
        code, upi = self.qr(B, amount=100, payee=0, game=one)
        self.assertEqual((code, upi), (409, None))
        self.assertEqual(self.qr(B, amount=100, payee=0)[0], 409)       # ₹100 to whoever is first now
        self.assertEqual(self.qr(B, amount=300, payee=0), (200, "cee@okaxis"))

    async def test_settled_games_can_move_to_the_new_address_here_too(self):
        one = await self.settle("One", "300", [A, B, C])
        db.set_web_admin(CHAT_ID, ADMIN_USER["id"], "Admin")
        db.set_web_admin_role(CHAT_ID, ADMIN_USER["id"], "owner")
        tok = self.head(ADMIN_USER)["X-Identity-Token"]

        def save(**body):
            r = self.web.patch(f"{self.base}/settings", headers=self.head(ADMIN_USER), json={"id_token": tok, **body})
            self.assertEqual(r.status_code, 204, r.text)
            return dues_svc.game_addresses(CHAT_ID, db.get_game_closure(one))["game"]
        self.assertEqual(save(upi_vpa="new@okaxis"), "group@okaxis")
        self.assertEqual(save(upi_vpa="new@okaxis"), "group@okaxis")
        self.assertEqual(save(upi_vpa="new@okaxis", upi_settled_too=True), "new@okaxis")
