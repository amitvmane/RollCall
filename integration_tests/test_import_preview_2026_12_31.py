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
