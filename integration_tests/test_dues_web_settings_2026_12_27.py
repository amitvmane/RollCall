"""Every dues setting Telegram has is on the web too, through the same
services (owner, 2026-12-27: "some of the settings are not present in webapp")."""
from unittest.mock import AsyncMock, patch

import db
from helpers import CHAT_ID, ADMIN_USER, USERS
from services import dues as dues_svc
from test_dues_calculations_2026_12_27 import settled
from test_dues_flow_2026_12_15 import _WebBase

A, B, C, D = USERS[:4]


class TestDuesSettingsOnWeb(_WebBase):

    def setUp(self):
        super().setUp()
        self.said = []

        async def say(_cid, text, **_k):
            self.said.append(text)
        self.enterContext(patch("bot_state.send_md_fallback", say))
        self.base = f"/api/v1/web/group/{self.gt}/dues"

    def call(self, method, path, body=None, uid=None):
        tok = self._tok(uid)
        return self.client.request(method, self.base + path, headers={"X-Identity-Token": tok},
                                   json=None if body is None else {**body, "id_token": tok})

    def ok(self, r):
        self.assertLess(r.status_code, 300, r.text)
        return r.json() if r.content else None

    async def test_settings_round_trip_and_the_group_is_told_once(self):
        body = {"upi_vpa": "game@upi", "treasury_upi": "fund@upi", "weekly_nudge": True,
                "weekly_report": True, "collector_rotation": True, "dues_round_step": 1}
        self.ok(self.call("PATCH", "/settings", body))
        s = self.ok(self.get("/settings"))
        for k, v in body.items():
            self.assertEqual(s[k], v, k)
        row = db.get_or_create_chat(CHAT_ID)
        self.assertTrue(row["dues_weekly_nudge"] and row["dues_report_enabled"] and row["collector_rotation"])
        self.assertEqual(len(self.said), 1)
        self.assertIn("fund@upi", self.said[0])
        self.ok(self.call("PATCH", "/settings", body))              # nothing changed: nothing said
        self.assertEqual(len(self.said), 1)
        self.ok(self.call("PATCH", "/settings", {"treasury_upi": ""}))
        self.assertIsNone(self.ok(self.get("/settings"))["treasury_upi"])

    async def test_penalty_tiers(self):
        self.ok(self.call("PUT", "/tiers/late15", {"amount": 75, "late_minutes_threshold": 15}))
        self.ok(self.call("PUT", "/tiers/late15", {"amount": 80}))       # minutes kept
        self.ok(self.call("PUT", "/tiers/gone", {"amount": 300, "is_ditch": True}))
        tiers = {t["name"]: t for t in self.ok(self.get("/tiers"))["tiers"]}
        self.assertEqual((tiers["late15"]["amount"], tiers["late15"]["late_minutes_threshold"]), (80, 15))
        self.assertEqual([n for n, t in tiers.items() if t["is_ditch"]], ["gone"])
        self.ok(self.call("DELETE", "/tiers/late15"))
        self.assertNotIn("late15", {t["name"] for t in self.ok(self.get("/tiers"))["tiers"]})
        self.assertTrue(all("Penalty tier" in t for t in self.said))

    async def test_add_someone_to_a_settled_game(self):
        db.upsert_chat_member(CHAT_ID, D["id"], D["first_name"], D.get("username"))
        old = await settled(self, collector=None, title="Old")
        await settled(self, collector=None, title="New")
        ids = [p["user_id"] for p in self.ok(self.get(f"/game/{old}/addable"))["people"]]
        self.assertIn(D["id"], ids)
        self.assertNotIn(A["id"], ids)
        body = {"member_name": D["first_name"], "user_id": D["id"], "rollcall_id": old}
        self.ok(self.call("POST", "/add-adhoc", body))
        self.assertEqual(self._balance(D["id"]), 40)
        self.assertEqual([e["rollcall_id"] for e in db.get_dues_entries(CHAT_ID, user_id=D["id"])], [old])
        self.assertEqual(self.call("POST", "/add-adhoc", body).status_code, 422)       # not twice
        self.assertEqual(self._balance(D["id"]), 40)
        self.assertNotIn(D["id"], [p["user_id"] for p in self.ok(self.get(f"/game/{old}/addable"))["people"]])
        self.assertEqual(self.get("/game/999999/addable").status_code, 404)

    async def test_remind_now(self):
        said = []
        db.set_system_config(f"dues_reminded:{CHAT_ID}", "")

        async def post(cid, text, **kw):
            said.append((cid, text))
        with patch("handlers.dues.send_md_fallback", post):
            self.assertEqual(self.ok(self.call("POST", "/remind", {}))["reminded"], 0)
            self.assertEqual(said, [])
            await settled(self, collector=None)
            self.assertEqual(self.ok(self.call("POST", "/remind", {}))["reminded"], 3)
            self.assertEqual([c for c, _ in said], [CHAT_ID])           # one post, no private messages
            self.assertIn("3 people owe", said[0][1])
            again = self.call("POST", "/remind", {})
            self.assertEqual((again.status_code, len(said)), (409, 1))

    async def test_import_preview_writes_nothing(self):
        text = "Zara 300 June\nBob -50"
        p = self.ok(self.call("POST", "/import", {"text": text, "preview": True}))
        self.assertEqual((p["count"], p["total"]), (2, 250))
        self.assertEqual(db.get_dues_balance(CHAT_ID, member_name="Zara"), 0)
        self.assertEqual(self.said, [])
        self.ok(self.call("POST", "/import", {"text": text, "preview": False}))
        self.assertEqual(db.get_dues_balance(CHAT_ID, member_name="Zara"), 300)
        self.assertIn("Dues imported", self.said[0])
        self.assertEqual(self.call("POST", "/import", {"text": "nonsense", "preview": False}).status_code, 422)

    async def test_export_is_the_same_file(self):
        await settled(self, collector=None)
        r = self.get("/export")
        self.assertIn("text/csv", r.headers["content-type"])
        self.assertEqual(r.text, dues_svc.dues_export_csv(CHAT_ID))

    async def test_new_season(self):
        rc = await self._ended_game("Open", "100", (A, B))
        self.assertEqual(self.get("/new-season").status_code, 422)            # a game is unsettled
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        self.assertEqual(self.ok(self.get("/new-season"))["members"], 2)
        self.ok(self.call("POST", "/new-season", {"zero_fund": True}))
        self.assertEqual((self._balance(A["id"]), db.get_fund_balance(CHAT_ID)), (0, 0))
        self.assertIn("Season closed", self.said[-1])

    async def test_members_are_refused(self):
        with patch("api.routes.dues.check_web_admin_live", AsyncMock(return_value=False)):
            for m, p, b in (("GET", "/export", None), ("GET", "/new-season", None), ("GET", "/game/1/addable", None),
                            ("GET", "/fund/history", None), ("POST", "/remind", {}), ("POST", "/import", {"text": "A 1"}),
                            ("POST", "/new-season", {"zero_fund": True}), ("PATCH", "/settings", {"weekly_nudge": True}),
                            ("PUT", "/tiers/x", {"amount": 5}), ("DELETE", "/tiers/late_short", None)):
                self.assertEqual(self.call(m, p, b, uid=A["id"]).status_code, 403, f"{m} {p}")
