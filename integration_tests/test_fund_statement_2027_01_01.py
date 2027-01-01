"""The monthly treasury statement. In January 2027 it said "In ₹3.50, Out ₹2,
Fund balance ₹150" in a group that had taken ₹350 and spent ₹200: its rows were
from before paise and were shown unconverted."""
import ast
import pathlib
import random
import re
from collections import defaultdict
from datetime import datetime, timezone
from unittest.mock import patch

import data_audit
import db
import money
from services import dues as dues_svc

from helpers import ADMIN_USER, CHAT_ID, get_mock_bot
from test_paise_2026_12_27 import A, B, _Paise, _upgrade

DEC = ("2026-11-30 18:30:00", "2026-12-31 18:30:00", "December 2026")       # IST


class TestStatement(_Paise):

    def fund(self, kind, amount, what, at, rc=None):
        with patch.object(db, "_dues_now", lambda: at):
            db.add_fund_transaction(CHAT_ID, rc, kind, amount, what, 1, "Admin")

    def text(self):
        return dues_svc.fund_statement_text(CHAT_ID, *DEC)

    def test_rows_from_before_paise_are_rupees(self):
        self.fund("penalty", 350, "Alice — late", "2026-12-06T10:00:00Z")
        self.fund("expense", -200, "Shuttlecocks", "2026-12-07T10:00:00Z")
        _upgrade()
        self.assertEqual(self.text(), "\n".join((
            "🏦 Treasury Fund Balance — December 2026", "", "Start of month: ₹0",
            "", "⬆️ Money in: ₹350", "  • Fines (1): ₹350",
            "", "⬇️ Money out: ₹200", "  • Shuttlecocks: ₹200",
            "", "💰 End of month: ₹150", "", "Fines count from the day they are given, paid or not.")))
        self.fund("topup", 1050, "from Bob", "2026-12-20T10:00:00Z")          # and paise, after
        self.assertIn("  • from Bob: ₹10.50", self.text())
        self.assertIn("End of month: ₹160.50", self.text())
        self.assertEqual(data_audit.check_money(CHAT_ID), [])

    def test_only_that_month_and_what_is_left_of_each(self):
        _upgrade()
        for kind, n, what, at, rc in (
                ("topup", 50000, "old", "2026-11-30T18:29:59Z", None),
                ("penalty", 10000, "Alice — late", "2026-11-30T18:30:00Z", None),
                ("penalty", 20000, "Bob — ditch", "2026-12-06T10:00:00Z", None),
                ("penalty", -20000, "Bob — ditch removed", "2026-12-06T10:05:00Z", None),
                ("subsidy", -30000, "subsidy for 'G'", "2026-12-06T11:00:00Z", 7),
                ("rounding", 100, "rounding", "2026-12-06T11:00:00Z", 7),
                ("adjustment", 29900, "cancellation reversal: G", "2026-12-06T12:00:00Z", 7),
                ("adjustment", -2500, "waiver: Bob — injured", "2026-12-07T10:00:00Z", None),
                ("topup", 99900, "January", "2026-12-31T18:30:00Z", None)):
            self.fund(kind, n, what, at, rc)
        s = dues_svc.fund_statement(CHAT_ID, *DEC[:2])
        self.assertEqual((s["opening"], s["in"], s["out"], s["closing"]),
                         (50000, [("Fines (1)", 10000)], [("Waived", 2500)], 57500))

    def test_random_months_against_a_separate_count(self):
        """Rows from before and after paise, over six months: every statement
        recounted here from the raw rows, and each month starts where the last ended."""
        rnd = random.Random(2027)
        kinds = (("penalty", "X — late"), ("expense", "balls"), ("topup", "kitty"), ("subsidy", "subsidy"),
                 ("rounding", "rounding"), ("adjustment", "waiver: X — y"), ("adjustment", "cancellation reversal: G"),
                 ("adjustment", "ad-hoc: X — G"), ("adjustment", "Season reset — fund zeroed"), ("adjustment", "other"))
        want = defaultdict(int)                                               # month → paise
        for era, unit in (("rupees", 100), ("paise", 1)):
            for _ in range(200):
                m, day = rnd.randint(7, 12), rnd.randint(1, 28)
                kind, what = rnd.choice(kinds)
                n = rnd.choice((-1, 1)) * rnd.randint(1, 900)
                self.fund(kind, n, what, f"2026-{m:02d}-{day:02d}T12:00:00Z", rnd.choice((None, 1, 2, 3)))
                want[m] += n * unit
            if era == "rupees":
                _upgrade()
        held = 0
        for m in range(7, 13):
            now = datetime(2026 + m // 12, m % 12 + 1, 1, 6, tzinfo=timezone.utc)
            s = dues_svc.fund_statement(CHAT_ID, *dues_svc.last_month(CHAT_ID, now)[:2])
            self.assertEqual(s["opening"], held, m)
            held += want[m]
            self.assertEqual(s["closing"], held, m)
            self.assertEqual(s["opening"] + sum(n for _, n in s["in"]) - sum(n for _, n in s["out"]), held, m)
            self.assertTrue(all(n > 0 for _, n in s["in"] + s["out"]), m)
        self.assertEqual(held, db.get_fund_balance(CHAT_ID))
        self.assertEqual(data_audit.check_money(CHAT_ID), [])

    def test_a_failed_read_is_never_zero(self):
        _upgrade()
        self.fund("topup", 35000, "kitty", "2026-12-06T10:00:00Z")
        for read in (lambda: db.get_fund_balance(CHAT_ID), lambda: db.get_fund_transactions(CHAT_ID),
                     lambda: db.get_fund_transactions_for_rollcall(1), lambda: db.get_dues_balance(CHAT_ID, user_id=1),
                     lambda: db.get_dues_entries(CHAT_ID), lambda: db.get_all_dues_balances(CHAT_ID), self.text):
            with patch.object(db, "_cursor", side_effect=RuntimeError("database is locked")), self.assertRaises(RuntimeError):
                read()
        with patch.object(db, "get_fund_balance", return_value=1), self.assertRaises(RuntimeError):
            self.text()                                                       # doesn't add up: not posted

    def test_many_expenses_stay_one_screen(self):
        _upgrade()
        for i in range(30):
            self.fund("expense", -1000, f"Item {i} " + "x" * 300, "2026-12-06T10:00:00Z")
        self.assertIn("  • 22 more: ₹220", self.text())
        self.assertLess(len(self.text()), 1500)

    def test_nothing_moved_says_nothing(self):
        self.assertEqual(self.text(), "")

    def test_last_month_is_the_groups(self):
        at = datetime(2026, 12, 31, 18, 45, tzinfo=timezone.utc)              # 00:15 on 1 Jan in India
        self.assertEqual(dues_svc.last_month(CHAT_ID, at), DEC)

    async def test_real_actions_add_up(self):
        _upgrade()
        dues_svc.fund_topup(CHAT_ID, 90000, "kitty", 1, "Admin")
        rc = await self._ended_game("G", "1000", (A, B))
        await dues_svc.close_game(CHAT_ID, 5000, 1, "Admin", target_rollcall_id=rc)
        dues_svc.log_expense(CHAT_ID, 1234, "balls", 1, "Admin")
        dues_svc.waive(CHAT_ID, A["first_name"], 500, "", 1, "Admin")
        s = dues_svc.fund_statement(CHAT_ID, "2000-01-01 00:00:00", "9999-01-01 00:00:00")
        self.assertEqual(sum(n for _, n in s["in"]) - sum(n for _, n in s["out"]), db.get_fund_balance(CHAT_ID))
        self.assertIn(("Paid towards games", 5000), s["out"])

    async def test_telegram_and_the_web_say_the_same(self):
        from handlers.dues import fund_history
        _upgrade()
        self.fund("topup", 35000, "kitty", "2026-12-06T10:00:00Z")
        with patch.object(dues_svc, "last_month", lambda *_a: DEC):
            await fund_history(self.msg("/fund_history month", ADMIN_USER))
            self.assertEqual(get_mock_bot().send_message.call_args.args[1], self.text())
            r = self.client.get(f"/api/v1/web/group/{self.gt}/dues/fund/history",
                                headers={"X-Identity-Token": self._tok()})
        self.assertEqual(r.json()["last_month"], self.text())

    def test_no_read_hands_out_unconverted_amounts(self):
        """A db.py reader that returns money rows goes through the one conversion."""
        src, bad = pathlib.Path(db.__file__).read_text(), []
        for f in ast.walk(ast.parse(src)):
            if isinstance(f, ast.FunctionDef):
                body = ast.get_source_segment(src, f)
                for m in re.finditer(r"SELECT\s((?:(?!SELECT).)*?)FROM\s+(dues_entries|fund_transactions|game_closures|penalty_tiers)", body, re.S):
                    if re.search(r"(?<!\()\*|amount|ground_cost|per_head|subsidy|remainder", m[1]) \
                            and not re.search(r"_AMOUNT|_money_rows|_closure_row", body):
                        bad.append(f.name)
        self.assertEqual(bad, [])
        self.assertEqual(money.fmt(CHAT_ID, 350)[0], "₹")
