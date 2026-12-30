"""The money adds up: what a collector is handed counts once, and every screen
shows the amount that will be charged and who gets it (owner, 2026-12-27)."""
import data_audit
import db
from helpers import CHAT_ID, ADMIN_USER, USERS, make_call
from services import dues as dues_svc
from test_dues_flow_2026_12_15 import _Base, _WebBase, _datas, _enable_dues

A, B, C = USERS[:3]


def _setup():
    _enable_dues(upi="group@upi")
    db.update_chat_settings(CHAT_ID, treasury_upi="fund@upi")


async def settled(t, collector=A, paid=True, upi="a@upi", title="Game"):
    """100 split three ways: 40 each, 20 to the fund; B also has a 50 penalty."""
    rc = await t._ended_game(title, "100", (A, B, C))
    if collector:
        dues_svc.set_collector(CHAT_ID, collector["first_name"], paid_ground=paid, collector_upi=upi,
                               admin_uid=1, admin_name="Admin", rollcall_id=rc)
    dues_svc.charge_tier(CHAT_ID, rc, "late_short", [{"member_name": "B", "_identity": B["id"]}], 1, "Admin")
    await dues_svc.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc)
    return rc


def pay(u, **kw):
    return dues_svc.mark_paid(CHAT_ID, u["first_name"], 1, "Admin", is_admin=True, known_identity=u["id"], **kw)


class TestCollectorCountedOnce(_Base):

    def setUp(self):
        super().setUp()
        _setup()

    def fund(self):
        return db.get_fund_balance(CHAT_ID)

    async def test_everyone_paid_collector_owes_only_the_funds_part(self):
        rc = await settled(self)
        self.assertEqual(self._balance(A["id"]), 40 - 100)
        r = pay(B)
        self.assertIn("₹40 to User1 + ₹50 to Treasury Fund Balance", r["announcement"])
        pay(C)
        self.assertEqual((self._balance(B["id"]), self._balance(C["id"])), (0, 0))
        # 100 out for the ground, 80 in from players, 40 own share.
        self.assertEqual(self._balance(A["id"]), 20)
        self.assertEqual(self.fund(), 70)                       # 50 paid in + the 20 A still holds
        self.assertEqual(dues_svc.payees(CHAT_ID, A["id"])[0]["upi"], "fund@upi")
        self.assertEqual(data_audit.check_money(CHAT_ID), [])
        self.assertTrue(rc)

    async def test_collector_who_did_not_front_the_ground_is_not_charged(self):
        await settled(self, paid=False)
        pay(C)
        self.assertEqual(self._balance(A["id"]), 40)
        self.assertEqual(data_audit.check_money(CHAT_ID), [])

    async def test_all_to_the_collector_or_all_to_the_fund(self):
        await settled(self)
        pay(B, receiver=A["id"])
        self.assertEqual(self._balance(A["id"]), -60 + 90)
        pay(C, receiver="fund")
        self.assertEqual(self._balance(A["id"]), 30)
        self.assertEqual((self._balance(B["id"]), self._balance(C["id"])), (0, 0))

    async def test_one_part_then_the_rest(self):
        await settled(self)
        self.assertEqual(pay(B, amount=50)["went_to"], "to Treasury Fund Balance")        # exactly the penalty
        self.assertEqual(self._balance(A["id"]), -60)
        self.assertEqual([p["amount"] for p in dues_svc.payees(CHAT_ID, B["id"])], [40])
        dues_svc.self_paid(CHAT_ID, B["id"], "User2", 40, "web")
        self.assertEqual((self._balance(A["id"]), self._balance(B["id"])), (-20, 0))

    async def test_wrong_collector_corrected_after_payments(self):
        rc = await settled(self)
        pay(C)
        dues_svc.set_collector(CHAT_ID, B["first_name"], paid_ground=True, collector_upi="b@upi",
                               admin_uid=1, admin_name="Admin", rollcall_id=rc)
        self.assertEqual(self._balance(A["id"]), 40)
        self.assertEqual(self._balance(B["id"]), 90 - 100 + 40)
        self.assertEqual(data_audit.check_money(CHAT_ID), [])

    async def test_game_reversed_leaves_the_collector_holding_the_cash(self):
        rc = await settled(self)
        pay(C)
        dues_svc.cancel_game_credit(CHAT_ID, rc, 1, "Admin")
        self.assertEqual((self._balance(A["id"]), self._balance(C["id"])), (40, -40))

    async def test_two_games_two_collectors(self):
        await settled(self, title="One")
        await settled(self, collector=C, upi="c@upi", title="Two")
        owed = dues_svc.payees(CHAT_ID, B["id"])
        self.assertEqual([(p["amount"], p["upi"]) for p in owed],
                         [(40, "a@upi"), (40, "c@upi"), (100, "fund@upi")])
        self.assertEqual(sum(p["amount"] for p in owed), self._balance(B["id"]))
        pay(B)
        self.assertEqual(self._balance(B["id"]), 0)
        self.assertEqual(data_audit.check_money(CHAT_ID), [])

    async def test_merged_collector_is_not_counted_twice(self):
        from unittest.mock import patch
        await settled(self)
        pay(C)
        with db._cursor() as cur:       # the same game, collected under an account merged into B
            cur.execute(f"UPDATE game_closures SET collector_uid = {db.ph()} WHERE chat_id = {db.ph()}",
                        (B["id"], CHAT_ID))
        with patch("services.account_merge.resolve_merged", lambda u: B["id"] if u == A["id"] else u):
            rows = dues_svc._received_deltas(CHAT_ID, dues_svc.db.get_game_closures(CHAT_ID)[0]["rollcall_id"],
                                             B["id"], "B", True, 1, "Admin")
        self.assertEqual(rows, [])

    async def test_audit_bites(self):
        rc = await settled(self)
        pay(C)
        db.add_dues_entry(CHAT_ID, rc, A["id"], "User1", "received", 7, None, 1, "Admin")
        fails = data_audit.check_money(CHAT_ID)
        self.assertTrue(any("collector was handed" in f for f in fails), fails)

    async def test_old_payments_are_listed_not_changed(self):
        rc = await settled(self)
        db.add_dues_entry(CHAT_ID, None, C["id"], "User3", "payment", -40, "received by Admin", 1, "Admin")
        before = self._balance(A["id"])
        (row,) = dues_svc.uncounted_collections(CHAT_ID)
        self.assertEqual((row["rollcall_id"], row["amount"], row["collector_uid"]), (rc, 40, A["id"]))
        self.assertEqual(self._balance(A["id"]), before)
        self.assertEqual(data_audit.check_money(CHAT_ID), [])


class TestSameAmountEverywhere(_Base):

    async def test_per_head_before_the_game_is_what_is_charged(self):
        from services.settings import get_individual_fee
        from services.web import get_group_web_token, get_rollcalls_by_group_token
        rc = await self.start_rc("Game")
        rc.event_fee = "100"
        rc.save()
        for u in (A, B, C):
            await self.vote_in(u)
        self.assertEqual(rc.per_head_fee(), "33.33")            # no dues: the plain split
        _setup()
        self.assertEqual(rc.per_head_fee(), "40")
        self.assertEqual(get_individual_fee(CHAT_ID)["individual_fee"], 40)
        web = get_rollcalls_by_group_token(get_group_web_token(CHAT_ID))
        self.assertEqual(web["rollcalls"][0]["fee_per_head"], "40")
        self.assertIn("40", rc.finishList())

    async def test_reminder_and_my_dues_name_the_same_payees(self):
        _setup()
        await settled(self)
        text = dues_svc.remind_dues(CHAT_ID)["announcement"]
        ground, fines = text.split("`a@upi`")[1].split("`fund@upi`")
        self.assertIn("₹40", ground)
        self.assertIn("₹50", fines)
        self.assertNotIn("group@upi", text)
        await self.dues_my_dues(self.msg("/my_dues", user=B))
        mine = self.sent_texts()[-1]
        self.assertIn("₹40 → `a@upi`", mine)
        self.assertIn("₹50 → `fund@upi`", mine)


class TestWhoReceivedIt(_WebBase):

    def setUp(self):
        super().setUp()
        _setup()

    async def test_panel_asks_and_records(self):
        await settled(self)
        from handlers import payment_panel as pay_panel
        pay_panel._sessions.clear()
        await pay_panel.send_payment_panel(CHAT_ID)
        (key, s), = pay_panel._sessions.items()
        i = next(i for i, r in enumerate(s.balances) if r["user_id"] == B["id"])
        text, kb = pay_panel._player_action_view(s, i)
        self.assertIn("Who received it?", text)
        data = [d for d in _datas(kb) if d.startswith("pay_to:")]
        self.assertTrue(all(len(d.encode()) <= 64 for d in data))
        one = next(d for d in data if d.endswith(f":{A['id']}:p"))
        await pay_panel.payment_panel_callback(make_call(one, ADMIN_USER, message_id=key[1]))
        self.assertEqual((self._balance(B["id"]), self._balance(A["id"])), (50, -20))

    async def test_web(self):
        await settled(self)
        r = self.get("/payees", user_id=B["id"])
        self.assertEqual([p["amount"] for p in r.json()["payees"]], [40, 50])
        r = self.post("/mark-paid", {"member_name": "User2", "user_id": B["id"], "amount": 90, "receiver": "fund"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((self._balance(B["id"]), self._balance(A["id"])), (0, -60))
        r = self.post("/mark-paid", {"member_name": "User3", "user_id": C["id"], "amount": 40, "receiver": A["id"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._balance(A["id"]), -20)
