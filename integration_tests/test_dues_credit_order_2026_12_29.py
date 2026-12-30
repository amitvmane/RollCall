"""Credits clear what was owed when they were given, never a later fine; and a
new season leaves the games before it alone (review, 2026-12-29)."""
import random

import data_audit
import db
from exceptions import incorrectParameter
from helpers import CHAT_ID, USERS
from services import dues as dues_svc
from test_dues_calculations_2026_12_27 import A, B, C, _setup, pay, settled
from test_dues_flow_2026_12_15 import _Base


def _owes(u):
    return [(p["amount"], p["to"]) for p in dues_svc.payees(CHAT_ID, u["id"])]


def _fine(u):
    dues_svc.mark_penalty(CHAT_ID, "late_short", u["first_name"], 1, "Admin", known_identity=u["id"])


class _Dues(_Base):
    def setUp(self):
        super().setUp()
        _setup()

    async def _last_season(self):
        rc = await settled(self)
        with db._cursor(commit=True) as cur:
            cur.execute(f"UPDATE rollcalls SET ended_at = {db.ph()} WHERE id = {db.ph()}",
                        ("2026-01-01 10:00:00", rc))
        dues_svc.new_season(CHAT_ID, False, 1, "Admin")
        return rc


class TestCreditOrder(_Dues):

    async def test_a_fine_after_a_waived_game_is_all_a_fine(self):
        await settled(self)
        dues_svc.waive(CHAT_ID, "User3", 40, "injured", 1, "Admin", known_identity=C["id"])
        _fine(C)
        self.assertEqual(_owes(C), [(50, "Treasury Fund Balance (fines)")])
        before = self._balance(A["id"])
        pay(C)
        self.assertEqual((self._balance(C["id"]), self._balance(A["id"])), (0, before))
        self.assertEqual(data_audit.check_money(CHAT_ID), [])

    async def test_a_fine_after_a_new_season_is_all_a_fine(self):
        await self._last_season()
        for u in (A, B, C):
            _fine(u)
            self.assertEqual(_owes(u), [(50, "Treasury Fund Balance (fines)")])

    async def test_reset_with_a_reversed_paid_game_and_a_debt(self):
        """The reset clears a mix (one game overpaid, one owed) completely."""
        first = await settled(self)
        pay(C)
        dues_svc.cancel_game_credit(CHAT_ID, first, 1, "Admin")
        await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=first)
        self.assertEqual(_owes(C), [])              # its own payment, used again
        await settled(self, title="Two")
        dues_svc.new_season(CHAT_ID, False, 1, "Admin")
        _fine(C)
        self.assertEqual(_owes(C), [(50, "Treasury Fund Balance (fines)")])

    async def test_credit_left_over_still_comes_off_the_next_charge(self):
        dues_svc.adjust_dues(CHAT_ID, "User3", -30, "paid ahead", 1, "Admin", known_identity=C["id"])
        await settled(self)
        self.assertEqual(_owes(C), [(10, "User1")])

    async def test_a_collector_keeps_each_game_apart(self):
        """What they still hold from a game they collected is the fund's; the
        next game's cost is its own collector's."""
        await settled(self)                                     # A paid the ground
        await settled(self, collector=B, upi="b@upi", title="Two")
        pay(B)
        pay(C)
        self.assertEqual(sorted(_owes(A)), sorted([(20, "Treasury Fund Balance"), (40, "User2")]))
        self.assertEqual(self._balance(A["id"]), 60)

    async def test_own_leftover_is_never_another_collectors(self):
        """No addresses at all: everything used to merge into one payee."""
        db.update_chat_settings(CHAT_ID, upi_vpa=None, treasury_upi=None)
        one = await settled(self, upi=None)
        await settled(self, collector=B, upi=None, title="Two")
        pay(B)
        pay(C)
        self.assertEqual(sorted(p["amount"] for p in dues_svc.payees(CHAT_ID, A["id"])), [20, 40])        # 2 × 40 taken, + own 40, − 100 ground: 20
        pay(A)
        self.assertEqual([e["memo"] for e in db.get_dues_entries_for_rollcall(one)
                          if e["entry_type"] == "payment" and e["user_id"] == A["id"]],
                         ["to the fund, noted by Admin"])
        self.assertEqual(self._balance(A["id"]), 0)

    async def test_takings_of_a_reversed_game_are_the_funds(self):
        one = await settled(self)
        await settled(self, collector=B, upi="a@upi", title="Two")      # same address as A's
        pay(C, receiver=A["id"])                                # both games' 40
        dues_svc.cancel_game_credit(CHAT_ID, one, 1, "Admin")
        self.assertEqual(sorted(_owes(A)), [(40, "User2"), (80, "Treasury Fund Balance")])
        pay(A)
        self.assertEqual(self._balance(A["id"]), 0)

    async def test_paid_back_after_becoming_the_collector(self):
        rc = await settled(self)
        pay(C)                                                  # to A
        dues_svc.set_collector(CHAT_ID, "User3", True, 1, "Admin", rollcall_id=rc, known_identity=C["id"])
        self.assertLess(self._balance(C["id"]), 0)
        dues_svc.pay_back(CHAT_ID, "User3", 1, "Admin", known_identity=C["id"])
        self.assertEqual(self._balance(C["id"]), 0)
        self.assertEqual(data_audit.check_money(CHAT_ID), [])

    async def test_parts_always_add_up_to_the_balance(self):
        rng = random.Random(7)
        games = [await settled(self, title=f"G{i}") for i in range(3)]
        for _ in range(300):
            kind = rng.choice(["penalty", "payment", "waiver", "adjustment", "share", "cancel_credit", "reimbursement"])
            amount = rng.randint(1, 60) * (1 if kind in ("penalty", "share") or
                                           kind == "adjustment" and rng.random() < .5 else -1)
            rc = rng.choice(games) if kind in ("share", "cancel_credit") or rng.random() < .3 else None
            db.add_dues_entry(CHAT_ID, rc, C["id"], "User3", kind, amount, None, 1, "Admin")
            parts = dues_svc.payees(CHAT_ID, C["id"])
            self.assertEqual(sum(p["amount"] for p in parts), max(0, self._balance(C["id"])))
            self.assertTrue(all(x["amount"] > 0 for p in parts for x in p["parts"]))


class TestLastSeasonIsClosed(_Dues):

    async def test_collector_and_late_joiner_refused(self):
        rc = await self._last_season()
        for by_id in (None, rc):
            with self.assertRaises(incorrectParameter):
                dues_svc.set_collector(CHAT_ID, "User2", True, 1, "Admin", rollcall_id=by_id)
            with self.assertRaises(incorrectParameter):
                dues_svc.add_adhoc(CHAT_ID, "User4", 1, "Admin", rollcall_id=by_id,
                                   known_identity=USERS[3]["id"])
        self.assertEqual([b for b in db.get_all_dues_balances(CHAT_ID) if b["balance"]], [])
        self.assertEqual(db.get_game_closure(rc)["collector_uid"], A["id"])


class TestLateMarkStays(_Dues):

    async def test_only_a_late_penalty_takes_the_late_mark_with_it(self):
        from services import late_arrivals
        dues_svc.add_penalty_tier(CHAT_ID, "nokit", 20, "no kit", 1, "Admin")
        rc = await self._ended_game("G", "100", (A, B, C))
        late_arrivals.set_late(CHAT_ID, rc, user_id=B["id"], proxy_name=None, late=True, marked_by=1)
        m = {"member_name": "B", "_identity": B["id"]}

        def save(tier):
            dues_svc.save_penalties(CHAT_ID, rc, [(m, tier)], 1, "Admin")
            return db.count_late_arrivals(CHAT_ID, [B["id"]])
        self.assertEqual([save("nokit"), save(None)], [1, 1])
        self.assertEqual([save("late_short"), save(None)], [1, 0])
