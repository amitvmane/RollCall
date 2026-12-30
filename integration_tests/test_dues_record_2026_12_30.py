"""The dues record (services/dues_record): one file a group's dues can be
rebuilt from when the bot or its database is gone (owner, 2026-12-30)."""
import json
import os
import tempfile
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import db
from bot_state import markup_sig
from exceptions import incorrectParameter
from helpers import ADMIN_USER, CHAT_ID, USERS, IntegrationBase, reset_db
from mock_helpers import get_mock_bot
from services import dues, dues_record as rec


class _Base(IntegrationBase):
    def setUp(self):
        self.enterContext(patch("money.EXACT", True))
        super().setUp()
        self.wipe()
        self.dir = tempfile.mkdtemp()
        self.enterContext(patch.dict(os.environ, {"BACKUP_DIR": self.dir}))
        rec._waiting.clear()
        bot = get_mock_bot()
        self.sent = self.enterContext(patch.object(bot, "send_document", AsyncMock(
            side_effect=lambda *a, **k: MagicMock(message_id=900 + self.sent.call_count))))
        self.edited = self.enterContext(patch.object(bot, "edit_message_media", AsyncMock()))

    def wipe(self):
        reset_db()
        with db._cursor(commit=True) as cur:                # reset_db leaves the settings
            cur.execute("DELETE FROM system_config WHERE key LIKE 'dues_record%'")
        self.mgr.clear_cache()
        rec._waiting.clear()

    async def game(self, title="Sunday", fee="300", settle=True, who=USERS[:3], guests=("=Raju", "Mohan, Jr")):
        dues.enable(CHAT_ID)
        db.update_chat_settings(CHAT_ID, upi_vpa="club@upi", treasury_upi="fund@upi")
        if not db.get_penalty_tiers(CHAT_ID):
            dues.seed_default_penalty_tiers(CHAT_ID)
        await self.start_rc(title)
        for u in who:
            await self.vote_in(u)
        rc = self.rc(0)
        from services import proxy
        for g in guests:
            await proxy.set_in_for(CHAT_ID, 1, "Admin", g)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        dues.set_game_fee(CHAT_ID, rc.id, fee, ADMIN_USER["id"], "Admin")
        dues.charge_tier(CHAT_ID, rc.id, db.get_penalty_tiers(CHAT_ID)[0]["name"],
                         [{"_identity": who[1]["id"], "member_name": who[1]["first_name"]}], 1, "Admin")
        if settle:
            dues.set_collector(CHAT_ID, "x", True, 1, "Admin", rollcall_id=rc.id, known_identity=who[0]["id"])
            await dues.close_game(CHAT_ID, 0, 1, "Admin", target_rollcall_id=rc.id)
        return rc.id

    def pay(self, u, amount=None):
        return dues.mark_paid(CHAT_ID, u["first_name"], 1, "Admin", amount=amount, is_admin=True,
                              known_identity=u["id"])

    def books(self):
        """What must come back: every balance and the fund."""
        return ({(b["user_id"] or b["member_name"]): b["balance"]
                 for b in db.get_all_dues_balances(CHAT_ID, nonzero_only=False) if b["balance"]},
                db.get_fund_balance(CHAT_ID))

    async def later(self, seconds):
        import time
        now = time.monotonic()
        with patch("services.dues_record.time.monotonic", return_value=now + seconds):
            await rec.tick()


class TestPuttingItBack(_Base):
    async def test_a_new_database_gets_every_balance_back(self):
        await self.game()
        self.pay(USERS[1])
        await self.game("Wednesday", "271.50")
        dues.adjust_dues(CHAT_ID, "Mohan, Jr", -12345, 'said "sorry"\nand paid', 1, "Admin")
        text, books = rec.build(CHAT_ID), self.books()
        self.assertTrue(books[0] and books[1])
        self.wipe()                                         # everything is gone
        self.assertEqual(self.books(), ({}, 0))
        r = rec.restore(CHAT_ID, text)
        self.assertEqual((r["applied"], r["wrong"]), (False, []))
        self.assertEqual(self.books(), ({}, 0), "a look first writes nothing")
        r = rec.restore(CHAT_ID, text, apply=True)
        self.assertEqual((r["applied"], r["wrong"], r["extra"]), (True, [], 0))
        self.assertEqual(self.books(), books)
        self.assertGreater(r["unlinked"], 0)
        again = rec.restore(CHAT_ID, text, apply=True)
        self.assertEqual((again["dues"], again["fund"]), (0, 0), "twice adds nothing")
        self.assertEqual(self.books(), books)

    async def test_an_older_backup_gets_only_what_is_missing_with_its_games(self):
        first = await self.game()
        kept = {t: self._dump(t) for t in ("dues_entries", "fund_transactions", "game_closures")}
        second = await self.game("Wednesday")
        self.pay(USERS[2])
        text, books = rec.build(CHAT_ID), self.books()
        for table, rows in kept.items():                    # back to the older backup's money
            with db._cursor(commit=True) as cur:
                cur.execute(f"DELETE FROM {table}")
                for row in rows:
                    cur.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join([db.ph()] * len(row))})",
                                tuple(row.values()))
        r = rec.restore(CHAT_ID, text, apply=True)
        self.assertEqual((r["games"], r["unlinked"], r["wrong"]), (1, 0, []))
        self.assertEqual(self.books(), books)
        self.assertEqual(db.get_game_closure(second)["ground_cost"], 30000)
        self.assertIsNotNone(db.get_game_closure(first))
        self.assertEqual(dues.unsettled_games(CHAT_ID), [], "a game settled before the loss can't be settled again")

    def _dump(self, table):
        with db._cursor() as cur:
            cur.execute(f"SELECT * FROM {table}")
            return [dict(r) for r in cur.fetchall()]

    async def test_old_numbers_never_land_on_new_games(self):
        await self.game()
        text = rec.build(CHAT_ID)
        self.wipe()
        with patch("db._dues_now", return_value="2030-01-01T00:00:00Z"):
            rc = await self.start_rc("Sunday")              # same id and title, another day
        with db._cursor(commit=True) as cur:
            cur.execute(f"UPDATE rollcalls SET created_at = '2030-01-01 00:00:00' WHERE id = {db.ph()}", (rc.id,))
        rec.restore(CHAT_ID, text, apply=True)
        self.assertEqual(db.get_dues_entries_for_rollcall(rc.id), [])
        self.assertIsNone(db.get_game_closure(rc.id))

    async def test_a_cut_or_foreign_file_is_refused(self):
        await self.game()
        text = rec.build(CHAT_ID)
        cut = "\n".join(line for i, line in enumerate(text.splitlines()) if not line.startswith("fund") or i % 2)
        for bad in (cut, "", "name,amount\nA,3\n", "\x00\x01"):
            with self.assertRaises(incorrectParameter):
                rec.restore(CHAT_ID, bad, apply=True)
        with self.assertRaises(incorrectParameter):
            rec.restore(CHAT_ID - 1, text, apply=True)

    async def test_the_file_reads_without_the_bot(self):
        await self.game()
        import csv
        import io
        rows = list(csv.DictReader(io.StringIO(rec.build(CHAT_ID))))
        owes = {r["name"]: r["amount"] for r in rows if r["section"] == "balance"}
        self.assertEqual(owes["Mohan, Jr"], "60")
        self.assertIn("'=Raju", owes)                       # never a formula
        self.assertEqual(sum(1 for r in rows if r["section"] == "game"), 1)

    async def test_the_script(self):
        import importlib.util
        path = os.path.join(os.path.dirname(__file__), "..", "scripts", "restore_dues_record.py")
        spec = importlib.util.spec_from_file_location("restore_dues_record", path)
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)
        await self.game()
        books, name = self.books(), os.path.join(self.dir, "r.csv")
        with open(name, "w", encoding="utf-8-sig", newline="") as f:
            f.write(rec.build(CHAT_ID))
        self.wipe()
        with patch("builtins.print"), patch("db.init_db"):
            self.assertEqual(script.main([name]), 0)
            self.assertEqual(self.books(), ({}, 0))
            self.assertEqual(script.main([name, "--apply"]), 0)
        self.assertEqual(self.books(), books)


class TestKeepingIt(_Base):
    def setUp(self):
        super().setUp()
        from handlers import dues as h
        self.h = h
        self.enterContext(patch.dict(h._reminders, clear=True))
        self.capt = self.enterContext(patch.object(get_mock_bot(), "edit_message_caption", AsyncMock()))
        rec._post_after.clear()
        db.set_system_config(f"dues_reminded:{CHAT_ID}", "")
        db.set_system_config(f"dues_nudge:{CHAT_ID}", "")

    async def sunday(self, day=3, hour=18, month=1):
        """The minute job of that evening: reminders, then what is left of the files."""
        import periodic_jobs
        real = datetime

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return real(2027, month, day, hour, 5, tzinfo=tz)
        rec._post_after.clear()
        with patch("services.dues_record.datetime", Clock), patch("periodic_jobs.datetime", Clock):
            await periodic_jobs._weekly_dues_nudges()
            await rec.post_weekly()

    def files(self):
        return sorted(f for f in os.listdir(os.path.join(self.dir, "dues")) if f.endswith(".csv"))

    async def test_in_the_week_only_the_backup_copy_changes(self):
        await self.game()
        await self.later(0)
        self.assertFalse(os.path.isdir(os.path.join(self.dir, "dues")) and self.files())      # still busy
        await self.later(rec.QUIET_SECONDS + 1)
        self.pay(USERS[2])
        await self.later(3 * rec.QUIET_SECONDS)
        await self.later(5 * rec.QUIET_SECONDS)
        await self.sunday(day=2)                            # Saturday
        await self.sunday(day=3, hour=17)
        self.sent.assert_not_called()
        self.edited.assert_not_called()
        name, = self.files()
        with open(os.path.join(self.dir, "dues", name), encoding="utf-8", newline="") as f:
            self.assertEqual(rec.parse(f.read())["about"]["dues"], db.money_counts()[CHAT_ID][0])

    async def test_sunday_is_one_message_the_reminder_with_the_file(self):
        await self.game()
        before = len(self.sent_texts())
        await self.sunday()
        await self.sunday(hour=19)
        self.sent.assert_called_once()
        kw = self.sent.call_args.kwargs
        plain = dues.remind_dues(CHAT_ID)["announcement"]
        self.assertTrue(kw["caption"].startswith(plain), kw["caption"])          # same people, same total
        self.assertIn("every balance and entry as of 3 Jan 2027", kw["caption"])
        self.assertIn("tg://user", kw["caption"])
        self.assertFalse(kw.get("disable_notification"))
        self.assertIn("duespay:me", markup_sig(kw["reply_markup"]))
        self.assertEqual(len(self.sent_texts()), before, "no second message")

    async def test_whoever_pays_comes_off_it_also_after_a_restart(self):
        await self.game()
        await self.sunday()
        foot = self.sent.call_args.kwargs["caption"].rsplit("\n\n", 1)[1]
        self.h._reminders.clear()
        self.h.restore_reminders()
        self.pay(USERS[2])
        await self.h.sync_reminder(CHAT_ID)
        text, _, mid = self.capt.call_args.args
        self.assertEqual(mid, 901)
        self.assertNotIn(USERS[2]["first_name"], text)
        self.assertTrue(text.endswith(foot), text)
        self.edited.assert_not_called()                     # the file itself stays as sent
        self.capt.side_effect = Exception("message to edit not found")
        self.pay(USERS[1])
        await self.h.sync_reminder(CHAT_ID)
        self.assertNotIn(CHAT_ID, self.h._reminders)

    async def test_no_reminder_the_file_goes_alone_and_silent_if_money_moved(self):
        await self.game()
        dues.stamp_reminded(CHAT_ID)
        with patch("services.dues.reminded_hours_ago", return_value=5.0):       # an admin just reminded everyone
            await self.sunday()
        kw = self.sent.call_args.kwargs
        self.assertTrue(kw["disable_notification"])
        self.assertNotIn("tg://", kw["caption"])            # nobody is tagged
        said = dues.remind_dues(CHAT_ID)["announcement"].split(" — ", 1)[1].split("\n")[0]
        self.assertTrue(kw["caption"].startswith(f"📒 *Dues record* — {said}\n"), kw["caption"])
        dues.set_weekly(CHAT_ID, "nudge", False, 1, "Admin")
        await self.sunday(day=10)
        self.sent.assert_called_once()                      # nothing moved
        self.pay(USERS[2])
        await self.sunday(day=17)
        self.assertEqual(self.sent.call_count, 2)

    async def test_a_long_list_goes_as_text_and_the_file_after_it(self):
        await self.game()
        for i in range(60):
            dues.adjust_dues(CHAT_ID, f"Somebody Longname {i}", 100, "", 1, "Admin")
        before = len(self.sent_texts())
        await self.sunday()
        self.assertEqual(len(self.sent_texts()), before + 1)
        self.sent.assert_called_once()
        self.assertTrue(rec.fits(self.sent.call_args.kwargs["caption"]))
        self.assertTrue(self.sent.call_args.kwargs["disable_notification"])

    async def test_a_list_that_grows_on_the_file_is_cut_by_whole_lines(self):
        await self.game()
        await self.sunday()
        for i in range(60):
            dues.adjust_dues(CHAT_ID, f"Somebody Longname {i}", 100, "", 1, "Admin")
        await self.h.sync_reminder(CHAT_ID)
        text = self.capt.call_args.args[0]
        self.assertTrue(rec.fits(text))
        self.assertIn("…the whole list: /dues", text)

    async def test_the_file_failing_never_costs_the_reminder(self):
        await self.game()
        before = len(self.sent_texts())
        self.sent.side_effect = Exception("Bad Gateway")
        with self.assertLogs(level="ERROR"):
            await self.sunday()
        self.assertIn("Dues reminder", self.sent_texts()[before])
        self.sent.side_effect = lambda *a, **k: MagicMock(message_id=950)
        self.sent.reset_mock()
        await self.sunday(hour=19)
        self.sent.assert_called_once()                      # an hour later, alone

    async def test_a_database_that_lost_entries_never_overwrites_the_record(self):
        await self.game()
        await rec.post(CHAT_ID)
        folder = os.path.join(self.dir, "dues")
        good = {f: open(os.path.join(folder, f), encoding="utf-8").read() for f in self.files()}
        self.wipe()                                         # its own memory of the post is gone too
        dues.enable(CHAT_ID)
        dues.adjust_dues(CHAT_ID, "Zoya", 100, "", 1, "Admin")
        with self.assertLogs(level="ERROR"):
            rec.save(CHAT_ID)
        rec.save(CHAT_ID)                                   # still to be said
        await rec.post(CHAT_ID)
        self.assertIn("fewer entries", self.sent.call_args.kwargs["caption"])
        await rec.post(CHAT_ID)
        self.assertNotIn("fewer entries", self.sent.call_args.kwargs["caption"])
        for name, text in good.items():
            self.assertEqual(open(os.path.join(folder, name), encoding="utf-8").read(), text)

    async def test_off_still_goes_to_the_backup_folder(self):
        await self.game()
        rec.set_on(CHAT_ID, False, 1, "Admin")
        await self.later(0)
        await self.later(rec.QUIET_SECONDS + 1)
        await self.sunday()
        self.sent.assert_not_called()
        self.assertTrue(self.files())

    async def test_the_command(self):
        from handlers.dues import dues_record
        dues.enable(CHAT_ID)
        await dues_record(self.msg("/dues_record", ADMIN_USER))
        self.assertIn("No dues recorded", self.sent_texts()[-1])
        await self.game()
        await dues_record(self.msg("/dues_record", ADMIN_USER))
        self.sent.assert_called_once()
        await dues_record(self.msg("/dues_record off", ADMIN_USER))
        self.assertFalse(rec.is_on(CHAT_ID))
        await dues_record(self.msg("/dues_record on", ADMIN_USER))
        self.assertEqual(self.sent.call_count, 2)
        await dues_record(self.msg("/dues_record email", ADMIN_USER))
        self.assertIn("Link your email", self.sent_texts()[-1])


class TestByEmailAndWeb(_Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {
            "TELEGRAM_TOKEN": "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY", "SMTP_HOST": "smtp.test",
            "SMTP_FROM": "bot@test", "WEB_BASE_URL": "https://rc.test"}))
        from fastapi.testclient import TestClient
        from api.identity import issue_identity_token
        from api.main import app
        from api.rate_limit import reset_buckets_for_tests
        reset_buckets_for_tests()
        self.http = TestClient(app)
        self.base = f"/api/v1/web/group/{db.get_or_create_chat(CHAT_ID)['group_web_token']}/dues"
        db.set_web_admin(CHAT_ID, ADMIN_USER["id"], "Admin")
        self.admin, self.member = issue_identity_token(ADMIN_USER["id"]), issue_identity_token(USERS[4]["id"])
        self.mails = []

        async def send(to, subject, text, headers=None, attachment=None):
            self.mails.append((to, subject, attachment))
        self.enterContext(patch("services.email_auth.send_mail", new=send))

    def link(self):
        from services import principals
        principals.link(principals.for_telegram(ADMIN_USER["id"], "Admin"), principals.EMAIL, "admin@test.example")

    async def test_download_is_for_admins(self):
        await self.game()
        r = self.http.get(f"{self.base}/record", headers={"X-Identity-Token": self.admin})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(rec.parse(r.content.decode("utf-8"))["about"]["chat_id"], CHAT_ID)
        with patch("api.web_admin.check_web_admin_live", AsyncMock(return_value=False)), \
                patch("api.routes.dues.check_web_admin_live", AsyncMock(return_value=False), create=True):
            self.assertIn(self.http.get(f"{self.base}/record", headers={"X-Identity-Token": self.member}).status_code,
                          (401, 403))
        self.assertIn(self.http.get(f"{self.base}/record").status_code, (401, 403, 422))

    async def test_settings_and_the_sunday_email(self):
        await self.game()

        def settings():
            return self.http.get(f"{self.base}/settings", headers={"X-Identity-Token": self.admin}).json()

        def save(**kw):
            return self.http.patch(f"{self.base}/settings", json={"id_token": self.admin, **kw},
                                   headers={"X-Money-Decimals": "2"}).status_code
        self.assertEqual((settings()["dues_record"], settings()["dues_record_email"]), (True, None))
        self.assertEqual(save(dues_record_email=True), 422)     # no address linked
        self.link()
        self.assertIs(settings()["dues_record_email"], False)
        self.assertEqual(save(dues_record_email=True), 204)
        self.assertIs(settings()["dues_record_email"], True)
        self.assertEqual(save(dues_record=False), 204)
        self.assertFalse(settings()["dues_record"])

        from services import email_notify
        real = datetime

        async def sunday(day, hour=20):
            with patch("services.dues_record.datetime") as clock:
                clock.now.side_effect = lambda tz=None: real(2027, 1, day, hour, 5, tzinfo=tz)
                await rec.mail_weekly()
            return await email_notify.deliver_due()
        await sunday(2)                                         # a Saturday
        await sunday(3, 19)
        self.assertEqual(self.mails, [])
        await sunday(3)
        await sunday(3)
        self.assertEqual([m[0] for m in self.mails], ["admin@test.example"])
        self.assertEqual(rec.parse(self.mails[0][2][1].decode("utf-8"))["about"]["chat_id"], CHAT_ID)
        await sunday(10)
        self.assertEqual(len(self.mails), 1, "no money moved: no mail")
        self.pay(USERS[2])
        with patch("api.web_admin.check_web_admin_live", AsyncMock(return_value=False)):
            await sunday(17)
        self.assertEqual(len(self.mails), 1, "no longer an admin")

    async def test_the_file_is_attached_for_real(self):
        from services import email_auth
        server = MagicMock()
        with patch("services.email_auth.smtplib.SMTP", return_value=server):
            email_auth._send_blocking("a@test.example", "S", "text", None, ("r.csv", b"a,b\n"))
        msg = server.send_message.call_args.args[0]
        self.assertEqual([p.get_filename() for p in msg.iter_attachments()], ["r.csv"])

    def test_a_mail_choice_that_is_broken_json_is_nobody(self):
        db.set_system_config(f"dues_record_mail:{CHAT_ID}", "{")
        self.assertEqual(rec._mailed_to(CHAT_ID), [])
        self.assertEqual(json.loads(json.dumps(rec._state(CHAT_ID))), {})
