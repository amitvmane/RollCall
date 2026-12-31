"""Bringing in old balances says what it will do before it does it, on the web
and in Telegram (owner, 2026-12-31)."""
from unittest.mock import AsyncMock, patch

import db
from exceptions import incorrectParameter, staleAmount
from helpers import ADMIN_USER, CHAT_ID, USERS, IntegrationBase, make_call
from mock_helpers import get_mock_bot
from services import dues

A, B = USERS[:2]
LIST = "Alice 300 June games\nBob -50 overpaid\nAlise 20"


class TestImport(IntegrationBase):
    def setUp(self):
        self.enterContext(patch("money.EXACT", True))
        super().setUp()
        from handlers import dues as h
        self.h = h
        h._imported.clear()
        self.enterContext(patch.object(h, "is_chat_admin", AsyncMock(return_value=True)))
        db.upsert_chat_member(CHAT_ID, A["id"], "Alice")
        db.upsert_chat_member(CHAT_ID, B["id"], "Bob")
        dues.enable(CHAT_ID)
        dues.adjust_dues(CHAT_ID, "Alice", 10000, "", 1, "Admin")

    def owes(self, u):
        return db.get_dues_balance(CHAT_ID, user_id=u["id"])

    def look(self, text=LIST):
        return dues.import_dues(CHAT_ID, text, 1, "Admin", preview=True)

    def test_each_line_says_before_and_after(self):
        r = self.look()
        self.assertEqual([e["line"] for e in r["entries"]],
                         ["Alice: owes ₹100 now → ₹400", "Bob: owes nothing now → ₹50 in credit", "Alise: owes ₹20"])
        self.assertEqual([(e["is_new_name"], e["similar"]) for e in r["entries"]],
                         [(False, None), (False, None), (True, "Alice")])
        self.assertEqual((self.owes(A), self.owes(B)), (10000, 0))         # nothing saved

    def test_the_same_person_twice_adds_up(self):
        r = self.look("Alice 50\nalice -200")
        self.assertEqual([(e["balance"], e["after"]) for e in r["entries"]], [(10000, 15000), (15000, -5000)])

    def test_saving_does_what_was_shown(self):
        r = self.look()
        done = dues.import_dues(CHAT_ID, LIST, 1, "Admin", check=r["check"])
        self.assertEqual([e["balance"] for e in done["entries"]], [e["after"] for e in r["entries"]])

    def test_twice_or_after_a_payment_saves_nothing(self):
        r = self.look()
        dues.import_dues(CHAT_ID, LIST, 1, "Admin", check=r["check"])
        with self.assertRaises(staleAmount):                                # sent again by a retry
            dues.import_dues(CHAT_ID, LIST, 1, "Admin", check=r["check"])
        self.assertEqual(self.owes(A), 40000)
        r = self.look("Bob 10")
        dues.adjust_dues(CHAT_ID, "Bob", 500, "", 1, "Admin")
        with self.assertRaises(staleAmount):
            dues.import_dues(CHAT_ID, "Bob 10", 1, "Admin", check=r["check"])
        self.assertEqual(self.owes(B), -5000 + 500)

    def test_a_name_of_two_people_or_a_zero_is_refused_when_checking(self):
        db.upsert_chat_member(CHAT_ID, USERS[2]["id"], "Bob")
        with self.assertRaisesRegex(incorrectParameter, "Line 2: .*Bob"):
            self.look("Alice 5\nBob 10")
        with self.assertRaisesRegex(incorrectParameter, "Line 1"):
            self.look("Alice 0")

    async def test_telegram_asks_first_and_the_list_becomes_the_result(self):
        cmd = self.msg(f"/import_dues\n{LIST}", ADMIN_USER)
        await self.h.import_dues(cmd)
        text = self.sent_texts()[-1]
        self.assertIn("Alice: owes ₹100 now → ₹400", text)
        self.assertIn("did you mean Alice?", text)
        self.assertEqual(self.owes(A), 10000)
        kb = get_mock_bot().send_message.call_args.kwargs["reply_markup"]
        add = self.h._import_view(CHAT_ID, LIST)[1]
        from bot_state import kb_rows
        data = [b.callback_data for row in kb_rows(kb) for b in row]
        self.assertEqual(data, [b.callback_data for row in kb_rows(add) for b in row])
        sent = len(self.sent_texts())
        for _ in range(2):                                                  # a double tap
            call = make_call(data[0], ADMIN_USER)
            call.message.reply_to_message.text = cmd.text
            await self.h.import_dues_callback(call)
        self.assertEqual((self.owes(A), self.owes(B)), (40000, -5000))
        self.assertEqual(len(self.sent_texts()), sent)                      # edited, no second message
        self.assertIn("Dues imported", get_mock_bot().edit_message_text.call_args.args[0])   # the result stays

    async def test_changed_meanwhile_shows_the_new_sums(self):
        check = self.look("Alice 300")["check"]
        dues.adjust_dues(CHAT_ID, "Alice", 100, "", 1, "Admin")
        call = make_call(f"dues_import:{check}", ADMIN_USER, message_id=640)
        call.message.reply_to_message.text = "/import_dues\nAlice 300"
        await self.h.import_dues_callback(call)
        self.assertEqual(self.owes(A), 10100)
        self.assertIn("owes ₹101 now → ₹401", get_mock_bot().edit_message_text.call_args.args[0])

    async def test_cancel_a_member_and_a_deleted_list(self):
        check = self.look()["check"]
        call = make_call("dues_import:no", ADMIN_USER)
        await self.h.import_dues_callback(call)
        call = make_call(f"dues_import:{check}", ADMIN_USER)
        call.message.reply_to_message = None
        await self.h.import_dues_callback(call)
        self.assertIn("list is gone", get_mock_bot().answer_callback_query.call_args.args[1])
        with patch.object(self.h, "is_chat_admin", AsyncMock(return_value=False)):
            call = make_call(f"dues_import:{check}", B)
            call.message.reply_to_message.text = f"/import_dues\n{LIST}"
            await self.h.import_dues_callback(call)
        self.assertEqual((self.owes(A), self.owes(B)), (10000, 0))


class TestPaidToSomeone(TestImport):
    """"/import_dues Sanat sanat@upi": the whole list is to be paid to Sanat."""

    def setUp(self):
        super().setUp()
        dues.adjust_dues(CHAT_ID, "Alice", -10000, "", 1, "Admin")
        db.update_chat_settings(CHAT_ID, upi_vpa="club@upi", treasury_upi="fund@upi")
        self.sanat = USERS[2]
        db.upsert_chat_member(CHAT_ID, self.sanat["id"], "Sanat", username="sanat_k")

    # The parent's tests are not run twice.
    test_each_line_says_before_and_after = test_the_same_person_twice_adds_up = None
    test_saving_does_what_was_shown = test_twice_or_after_a_payment_saves_nothing = None
    test_a_name_of_two_people_or_a_zero_is_refused_when_checking = None
    test_telegram_asks_first_and_the_list_becomes_the_result = None
    test_changed_meanwhile_shows_the_new_sums = test_cancel_a_member_and_a_deleted_list = None

    def add(self, who, text="Alice 300 June games\nBob 150"):
        return dues.import_dues(CHAT_ID, text, 1, "Admin", pay_to=who)

    def pays(self, u):
        return [(p["amount"], p["to"], p["upi"]) for p in dues.payees(CHAT_ID, u["id"])]

    def test_a_member_or_a_name_with_upi(self):
        for who, name, upi in (("Sanat", "Sanat", None), ("@sanat_k", "Sanat", None),
                               ("to Sanat sanat@upi", "Sanat", "sanat@upi"), (f"id:{self.sanat['id']}", "Sanat", None),
                               ("Ravi Kumar ravi.k@okaxis", "Ravi Kumar", "ravi.k@okaxis")):
            with self.subTest(who=who):
                r = dues.import_dues(CHAT_ID, "Alice 300", 1, "Admin", preview=True, pay_to=who)
                self.assertIn(name, r["to"]["label"])
                self.assertEqual(r["to"]["upi"], upi)
                self.assertIn(name, r["to_line"])
        self.assertEqual(dues.import_dues(CHAT_ID, "Alice 300", 1, "A", preview=True)["to_line"],
                         "Everyone here pays Treasury Fund Balance.")

    def test_refused_when_it_isnt_clear_who(self):
        for who, text, why in (("Ravi", "Alice 300", "add their UPI ID"), ("sanat@upi", "Alice 300", "Whose UPI"),
                               ("id:987654", "Alice 300", "isn't known"), ("Sanat", "Bob 10\nAlice -300", "Line 2: a minus"),
                               ("Sanat", "Sanat 300", "can't owe themselves"),
                               ("Ravi ravi@upi", "ravi 300", "can't owe themselves")):
            with self.subTest(who=who), self.assertRaisesRegex(incorrectParameter, why):
                self.add(who, text)
        db.upsert_chat_member(CHAT_ID, USERS[3]["id"], "Sanat")
        with self.assertRaisesRegex(incorrectParameter, "multiple members"):
            self.add("Sanat sanat@upi")
        self.assertEqual(self.owes(A), 0)

    def test_every_surface_says_sanat(self):
        self.add("Sanat sanat@upi")
        dues.adjust_dues(CHAT_ID, "Alice", 2000, "", 1, "Admin")            # and ₹20 to the group
        label = dues._receiver_label(CHAT_ID, {"user_id": self.sanat["id"], "name": ""})
        self.assertEqual(sorted(self.pays(A)), [(2000, "the group", "club@upi"), (30000, label, "sanat@upi")])
        self.assertEqual(self.pays(B), [(15000, label, "sanat@upi")])
        said = dues.remind_dues(CHAT_ID)["announcement"]
        self.assertIn("· `sanat@upi`", said)
        self.assertEqual(sum(t["amount"] for g in dues.by_game(CHAT_ID, A["id"]) for t in g["to"]), 32000)
        for e in db.get_dues_entries(CHAT_ID, limit=9):
            self.assertNotIn("payto:", dues.entry_text(e, CHAT_ID) + dues.memo_text(e, CHAT_ID))
        self.assertEqual(self.owes(self.sanat), 0)                          # his own balance is his own

    def test_payments_name_him_and_come_off_the_right_part(self):
        for who in ("Sanat sanat@upi", "Ravi ravi@upi"):                    # a member, and somebody outside
            with self.subTest(who=who):
                name = who.split()[0]
                self.add(who, "Alice 300")
                dues.adjust_dues(CHAT_ID, "Alice", 2000, "", 1, "Admin")
                r = dues.mark_paid(CHAT_ID, "Alice", 1, "Amit", amount=10000, is_admin=True, receiver=next(
                    p["receiver_uid"] for p in dues.payees(CHAT_ID, A["id"]) if p["receiver_uid"] is not None))
                self.assertRegex(r["receipt"], rf"₹100 to {name}.*, noted by Amit$")
                self.assertEqual(sorted(p[0] for p in self.pays(A)), [2000, 20000])
                r = dues.mark_paid(CHAT_ID, "Alice", 1, "Amit", is_admin=True)
                self.assertRegex(r["went_to"], rf"₹200 to {name}")
                self.assertIn("₹20 to Treasury Fund Balance", r["went_to"])
                self.assertEqual((self.pays(A), self.owes(A)), ([], 0))
        self.assertEqual(self.owes(self.sanat), 0)

    def test_paid_to_the_fund_instead_and_a_later_debt(self):
        self.add("Sanat sanat@upi", "Alice 300")
        dues.mark_paid(CHAT_ID, "Alice", 1, "Amit", is_admin=True, receiver="fund")
        self.assertEqual(self.owes(A), 0)
        dues.adjust_dues(CHAT_ID, "Alice", 500, "", 1, "Admin")
        self.assertEqual(self.pays(A), [(500, "the group", "club@upi")])

    def test_a_correction_and_a_new_address(self):
        self.add("Sanat old@upi", "Alice 300")
        dues.adjust_dues(CHAT_ID, "Alice", -10000, "wrong", 1, "Admin")
        self.assertEqual([(p[0], p[2]) for p in self.pays(A)], [(20000, "old@upi")])
        self.add("Sanat new@upi", "Alice 50")
        self.assertEqual([(p[0], p[2]) for p in self.pays(A)], [(25000, "new@upi")])

    async def test_the_payment_panel_and_the_private_chat(self):
        from bot_state import kb_rows
        from handlers import my_dues, payment_panel as pay
        self.enterContext(patch.object(pay, "is_chat_admin", AsyncMock(return_value=True)))
        self.add("Ravi ravi@upi", "Alice 300")
        dues.adjust_dues(CHAT_ID, "Alice", 2000, "", 1, "Admin")
        s = pay._PaymentSession(chat_id=CHAT_ID, balances=[])
        pay._list_now(s)
        text, kb = pay._player_action_view(s, 0)
        buttons = [b for row in kb_rows(kb) for b in row]
        self.assertTrue(all(len(b.callback_data.encode()) <= 64 for b in buttons))
        one = next(b for b in buttons if b.text == "✅ ₹300 → Ravi")
        pay._sessions[(CHAT_ID, 71)] = s
        call = make_call(one.callback_data, ADMIN_USER, message_id=71)
        call.message.reply_markup = kb
        await pay.payment_panel_callback(call)
        self.assertEqual(self.pays(A), [(2000, "the group", "club@upi")])
        text, _ = my_dues._home(A["id"])
        self.assertIn("₹20", text)

    def test_two_addresses_of_one_collector_are_one_button(self):
        """Two buttons "→ Sanat" both recorded the first one's amount."""
        owed = [{"amount": n, "upi": u, "receiver_uid": 5, "receiver_name": "Sanat", "to": "Sanat",
                 "parts": [{"rollcall_id": i, "label": "x", "amount": n}]} for i, (n, u) in enumerate(((10, "a@x"), (20, "b@x")), 1)]
        one, = dues.by_receiver(owed)
        self.assertEqual((one["amount"], len(one["parts"])), (30, 2))

    async def test_telegram_with_a_tag(self):
        from types import SimpleNamespace as N
        cmd = self.msg("/import_dues 😀 sanat@upi\nAlice 300", ADMIN_USER)
        cmd.entities = [N(type="bot_command", offset=0, length=12, user=None),
                        N(type="text_mention", offset=13, length=2, user=N(id=self.sanat["id"]))]
        self.assertEqual(self.h._import_to(cmd), f"id:{self.sanat['id']} sanat@upi")
        await self.h.import_dues(cmd)
        self.assertRegex(self.sent_texts()[-1], r"Everyone here pays Sanat.*: `sanat@upi`")
        check = dues.import_dues(CHAT_ID, "Alice 300", 1, "A", preview=True, pay_to="Sanat sanat@upi")["check"]
        call = make_call(f"dues_import:{check}", ADMIN_USER, message_id=655)
        call.message.reply_to_message = cmd
        await self.h.import_dues_callback(call)
        self.assertEqual([p[2] for p in self.pays(A)], ["sanat@upi"])
        for text, to in (("/import_dues preview\nA 1", ""), ("/import_dues preview Sanat a@upi\nA 1", "Sanat a@upi"),
                         ("/import_dues\nA 1", ""), ("/import_dues@rollbot Sanat\nA 1", "Sanat")):
            self.assertEqual(self.h._import_to(N(text=text, entities=None)), to)

    def test_the_record_gives_it_back(self):
        from services import dues_record as rec
        self.add("Sanat sanat@upi")
        dues.mark_paid(CHAT_ID, "Alice", 1, "Amit", amount=10000, is_admin=True)
        want, text = (self.pays(A), self.pays(B)), rec.build(CHAT_ID)
        self.assertIn("June games (to Sanat", text)
        with db._cursor(commit=True) as cur:
            cur.execute("DELETE FROM dues_entries")
        rec.restore(CHAT_ID, text, apply=True)
        self.assertEqual((self.pays(A), self.pays(B)), want)
        again = rec.restore(CHAT_ID, text, apply=True)
        self.assertEqual(again["dues"], 0)

    def test_the_web_route(self):
        import os
        from fastapi.testclient import TestClient
        with patch.dict(os.environ, {"TELEGRAM_TOKEN": "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"}):
            from api.identity import issue_identity_token
            from api.main import app
            from api.rate_limit import reset_buckets_for_tests
            reset_buckets_for_tests()
            db.set_web_admin(CHAT_ID, ADMIN_USER["id"], "Admin")
            http, tok = TestClient(app), issue_identity_token(ADMIN_USER["id"])
            url = f"/api/v1/web/group/{db.get_or_create_chat(CHAT_ID)['group_web_token']}/dues"
            head = {"X-Identity-Token": tok, "X-Money-Decimals": "2"}

            def post(path, **kw):
                return http.post(url + path, json={"id_token": tok, **kw}, headers=head)
            p = post("/import", text="Alice 300", pay_to="Ravi ravi@upi").json()
            body = dict(text="Alice 300", pay_to="Ravi ravi@upi", preview=False, check=p["check"])
            self.assertEqual(post("/import", **body).status_code, 200)
            self.assertEqual(post("/import", **body).status_code, 409)
            who, = http.get(f"{url}/payees", params={"user_id": A["id"]}, headers=head).json()["payees"]
            r = post("/mark-paid", member_name="Alice", user_id=A["id"], amount=30000, receiver=who["receiver_uid"])
            self.assertLess(r.status_code, 300, r.text)
            self.assertEqual(self.owes(A), 0)
            self.assertEqual(post("/mark-paid", member_name="Alice", user_id=A["id"], amount=1, receiver="xyz").status_code, 422)
