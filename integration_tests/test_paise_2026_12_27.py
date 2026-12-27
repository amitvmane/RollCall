"""₹ to the paisa by default; amounts recorded before stay exactly as they
are, stored and shown (owner, 2026-12-27)."""
from unittest.mock import AsyncMock, patch

import data_audit
import db
import money
from helpers import CHAT_ID, ADMIN_USER, USERS, make_call
from services import dues as dues_svc
from test_dues_flow_2026_12_15 import _WebBase, _datas

A, B, C = USERS[:3]


def _raw(table):
    with db._cursor() as cur:
        cur.execute(f"SELECT id, amount, paise FROM {table} WHERE chat_id = {db.ph()} ORDER BY id", (CHAT_ID,))
        return [tuple(dict(r).values()) for r in cur.fetchall()]


def _upgrade():
    """The first start with the new code, on a database from before it."""
    money.EXACT = True
    with db._cursor(commit=True) as cur:
        db._start_paise(cur)
    money.forget(CHAT_ID)


class _Paise(_WebBase):

    def setUp(self):
        super().setUp()
        self.addCleanup(money.forget, CHAT_ID)
        self.addCleanup(setattr, money, "EXACT", False)
        self.said = []

        async def say(_cid, text, **_k):
            self.said.append(text)
        self.enterContext(patch("bot_state.send_md_fallback", say))

    async def settle(self, fee, players=(A, B, C), title="Game"):
        rc = await self._ended_game(title, fee, players)
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
        return rc

    def shown(self, u):
        return money.fmt(CHAT_ID, self._balance(u["id"]))

    def web(self, method, path, body, unit="2"):
        return self.client.request(method, f"/api/v1/web/group/{self.gt}/dues{path}",
                                   json={**body, "id_token": self._tok()},
                                   headers={"X-Money-Decimals": unit} if unit else {})


class TestNewGroup(_Paise):

    def setUp(self):
        super().setUp()
        _upgrade()

    async def test_exact_share_by_default(self):
        rc = await self.start_rc("Game")
        rc.event_fee = "100"
        rc.save()
        for u in (A, B, C):
            await self.vote_in(u)
        self.assertEqual(rc.per_head_fee(), "33.34")
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc.id)
        self.assertEqual(self.shown(A), "₹33.34")
        self.assertEqual(money.fmt(CHAT_ID, db.get_fund_balance(CHAT_ID)), "₹0.02")
        self.assertEqual(data_audit.check_money(CHAT_ID), [])

    async def test_a_new_group_starts_exact(self):
        row = db.get_or_create_chat(CHAT_ID - 5)
        self.assertEqual((row["paise"], row["dues_round_step"]), (1, 1))

    async def test_whole_rupees_read_as_before_and_paise_are_accepted(self):
        for text, stored, show in (("300", 30000, "₹300"), ("₹1,200", 120000, "₹1200"),
                                   ("11.22", 1122, "₹11.22"), ("-50.5", -5050, "₹-50.50")):
            self.assertEqual(money.parse(CHAT_ID, text), stored)
            self.assertEqual(money.fmt(CHAT_ID, stored), show)
        with self.assertRaises(Exception):
            money.parse(CHAT_ID, "11.222")

    async def test_rounding_can_still_be_chosen(self):
        from handlers import dues as h
        await h.set_round_step(self.msg("/set_round_step 5", ADMIN_USER))
        self.assertEqual(db.get_or_create_chat(CHAT_ID)["dues_round_step"], 500)
        await self.settle("100")
        self.assertEqual(self.shown(A), "₹35")
        await h.set_round_step(self.msg("/set_round_step exact", ADMIN_USER))
        self.assertEqual(db.get_or_create_chat(CHAT_ID)["dues_round_step"], 1)

    async def test_default_penalties_are_the_same_rupees(self):
        self.assertEqual({t["name"]: money.fmt(CHAT_ID, t["amount"]) for t in db.get_penalty_tiers(CHAT_ID)},
                         {"late_short": "₹50", "late_long": "₹100", "ditch": "₹200"})

    async def test_upi_asks_for_rupees_not_paise(self):
        dues_svc.set_upi(CHAT_ID, "club@upi", 1, "Admin")
        await self.settle("100")
        from api.identity import issue_identity_token  # noqa: F401
        tok = self.client.get(f"/api/v1/web/group/{self.gt}/dues/qr-token",
                              headers={"X-Identity-Token": self._tok(A["id"])}).json()["token"]
        from io import BytesIO
        with patch("utils.card_gen.qr_url_png", return_value=BytesIO(b"x")) as png:
            r = self.client.get(f"/api/v1/web/group/{self.gt}/dues/qr", params={"id_token": tok, "amount": 3334})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIn("&am=33.34&", png.call_args.args[0])
            from handlers.dues import _send_close_qr
            await _send_close_qr(CHAT_ID, "club@upi", 18000)
            self.assertIn("&am=180&", png.call_args.args[0])


class TestExistingGroup(_Paise):

    async def before(self):
        """₹100 ÷ 3 rounded up to 40 each, 20 to the fund; B paid 30."""
        self.old_rc = await self.settle("100", title="Old")
        dues_svc.mark_paid(CHAT_ID, B["first_name"], 1, "Admin", is_admin=True, known_identity=B["id"], amount=30)
        self.rows = (_raw("dues_entries"), _raw("fund_transactions"))
        return [self.shown(u) for u in (A, B, C)], money.fmt(CHAT_ID, db.get_fund_balance(CHAT_ID))

    async def test_old_dues_are_untouched_and_new_games_are_exact(self):
        was = await self.before()
        self.assertEqual(was, (["₹40", "₹10", "₹40"], "₹20"))
        _upgrade()
        self.assertEqual(([self.shown(u) for u in (A, B, C)],
                          money.fmt(CHAT_ID, db.get_fund_balance(CHAT_ID))), was)
        self.assertEqual({t["name"]: money.fmt(CHAT_ID, t["amount"]) for t in db.get_penalty_tiers(CHAT_ID)},
                         {"late_short": "₹50", "late_long": "₹100", "ditch": "₹200"})
        await self.settle("100", title="New")
        self.assertEqual([self.shown(u) for u in (A, B, C)], ["₹73.34", "₹43.34", "₹73.34"])
        self.assertEqual((_raw("dues_entries")[:len(self.rows[0])], _raw("fund_transactions")[:len(self.rows[1])]),
                         self.rows)                                    # stored rows: not one changed
        self.assertEqual([money.fmt(CHAT_ID, c["per_head"]) for c in db.get_game_closures(CHAT_ID)],
                         ["₹40", "₹33.34"])
        self.assertEqual(sum(p["amount"] for p in dues_svc.payees(CHAT_ID, B["id"])), self._balance(B["id"]))
        self.assertEqual(data_audit.check_money(CHAT_ID), [])

    async def test_old_game_reverses_exactly_and_old_debt_can_be_paid(self):
        await self.before()
        _upgrade()
        dues_svc.mark_paid(CHAT_ID, A["first_name"], 1, "Admin", is_admin=True, known_identity=A["id"])
        self.assertEqual(self._balance(A["id"]), 0)
        dues_svc.cancel_game_credit(CHAT_ID, self.old_rc, 1, "Admin")
        self.assertEqual([self.shown(u) for u in (A, B, C)], ["₹-40", "₹-30", "₹0"])
        self.assertEqual(db.get_fund_balance(CHAT_ID), 0)

    async def test_starting_twice_changes_nothing(self):
        dues_svc.set_round_step(CHAT_ID, 5, 1, "Admin")
        _upgrade()
        _upgrade()
        self.assertEqual(db.get_or_create_chat(CHAT_ID)["dues_round_step"], 500)

    async def test_rounding_at_the_default_becomes_exact(self):
        _upgrade()
        self.assertEqual(db.get_or_create_chat(CHAT_ID)["dues_round_step"], 1)

    async def test_a_button_sent_before_still_means_rupees(self):
        await self.before()
        _upgrade()
        from handlers import dues as h
        with patch("handlers.payment_panel.post_payment", AsyncMock()):
            await h.self_pay_callback(make_call(f"selfpay:{CHAT_ID}:40", A))
        self.assertEqual(self._balance(A["id"]), 0)
        self.assertEqual(h._read_btn_amount(CHAT_ID, h._btn_amount(CHAT_ID, 3334)), 3334)
        self.assertEqual(h._read_btn_amount(CHAT_ID, "50"), 5000)

    async def test_a_page_opened_before_must_refresh(self):
        await self.before()
        _upgrade()
        body = {"member_name": "User1", "user_id": A["id"], "amount": 40}
        for unit in (None, "0"):
            r = self.web("POST", "/mark-paid", body, unit=unit)
            self.assertEqual(r.status_code, 409)
            self.assertIn("Refresh", r.json()["detail"])
        self.assertEqual(self.shown(A), "₹40")
        self.assertEqual(self.web("POST", "/mark-paid", {**body, "amount": 4000}).status_code, 200)
        self.assertEqual(self._balance(A["id"]), 0)

    async def test_export_and_account_merge_read_old_rows_right(self):
        await self.before()
        _upgrade()
        self.assertIn(",40,owed,", dues_svc.dues_export_csv(CHAT_ID))
        from services.account_merge import _move_dues
        _move_dues(A["id"], C["id"], "Admin")
        self.assertEqual((self.shown(A), self.shown(C)), ("₹0", "₹80"))

    async def test_currency_change_resizes_penalties_once(self):
        _upgrade()
        dues_svc.set_currency(CHAT_ID, "USD", 1, "Admin")
        self.assertEqual(money.fmt(CHAT_ID, db.get_penalty_tier(CHAT_ID, "late_short")["amount"]), "$5.00")
        dues_svc.set_currency(CHAT_ID, "INR", 1, "Admin")
        self.assertEqual(money.fmt(CHAT_ID, db.get_penalty_tier(CHAT_ID, "late_short")["amount"]), "₹50")
        self.assertEqual(db.get_or_create_chat(CHAT_ID)["dues_round_step"], 1)

    async def test_no_query_sums_the_bare_column(self):
        import pathlib
        import re
        root = pathlib.Path(db.__file__).parent
        bad = [f"{f.relative_to(root)}: {m.group(0)}" for f in root.rglob("*.py")
               for m in re.finditer(r"SUM\((\w+\.)?amount\)[^\n]*f?\"", f.read_text())]
        self.assertEqual(bad, [])
