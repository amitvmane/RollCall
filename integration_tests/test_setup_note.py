"""
One-time "not set yet" note (2026-11-30): the panel hides a time, location
or fee that isn't set, so a rollcall that just opened — however it opened —
is followed once by a note naming what's missing and how to set it. Never on
a redraw, never when everything is set, never in shh mode.
"""
import os
import re
from datetime import datetime, timedelta

import db
from helpers import IntegrationBase, ADMIN_USER, USERS, CHAT_ID

ROOT = os.path.join(os.path.dirname(__file__), "..", "rollCall")


class TestSetupNote(IntegrationBase):

    def notes(self):
        return [t for t in self.sent_texts() if t.startswith("📝 Not set yet")]

    async def test_src_with_nothing_set_names_all_three_once(self):
        await self.start_rc("Sunday")
        notes = self.notes()
        self.assertEqual(len(notes), 1, self.sent_texts())
        note = notes[0]
        self.assertIn("'Sunday' (ID: 1): time, location, fee.", note)
        for cmd in ("/srt DD-MM-YYYY HH:MM", "/loc <place>", "/ef <amount>"):
            self.assertIn(cmd, note)
        # After the panel, not before it.
        texts = self.sent_texts()
        self.assertLess(next(i for i, t in enumerate(texts) if t.startswith("Title: Sunday")),
                        texts.index(note))

        # Votes redraw the panel — the note never comes back.
        await self.vote_in(USERS[0])
        await self.vote_in(USERS[1])
        self.assertEqual(len(self.notes()), 1)

    async def test_only_the_missing_items_and_the_rc_suffix(self):
        await self.start_rc("First")
        rc = self.rc()
        rc.location = "Turf 3"
        rc.event_fee = "600"
        rc.finalizeDate = datetime.now() + timedelta(days=1)
        rc.save()
        await self.start_roll_call(self.msg("/src Second", ADMIN_USER))
        note = self.notes()[-1]
        self.assertIn("'Second' (ID: 2)", note)
        self.assertIn("/loc <place> ::2", note)

    async def test_repeat_only_names_what_it_did_not_carry_over(self):
        # /repeat carries location and fee from the last game — so only the
        # time is missing.
        await self.start_rc("Weekly")
        rc = self.rc()
        rc.location = "Turf 3"
        rc.event_fee = "600"
        rc.save()
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        from helpers import get_mock_bot
        get_mock_bot().send_message.reset_mock()
        await self.repeat_roll_call(self.msg("/repeat", ADMIN_USER))
        notes = self.notes()
        self.assertEqual(len(notes), 1, self.sent_texts())
        self.assertIn(": time.", notes[0])
        self.assertNotIn("/loc", notes[0])

    async def test_nothing_when_all_set_or_shh(self):
        tmpl_fields = dict(location="Turf 3", eventfee="600", event_day="friday", event_time="19:00")
        db.create_or_update_template(CHAT_ID, "full", "Full Game", **tmpl_fields)
        await self.start_template(self.msg("/start_template full", ADMIN_USER))
        self.assertTrue(any(t.startswith("Title: Full Game") for t in self.sent_texts()))
        self.assertEqual(self.notes(), [])

        await self.shh(self.msg("/shh", ADMIN_USER))
        await self.start_roll_call(self.msg("/src Quiet", ADMIN_USER))
        self.assertEqual(self.notes(), [])

    async def test_dues_groups_hear_the_fee_is_needed(self):
        db.get_or_create_chat(CHAT_ID)
        db.update_chat_settings(CHAT_ID, dues_enabled=1)
        await self.start_rc("Paid")
        note = self.notes()[0]
        self.assertIn("fee (needed for /settle_dues)", note)
        self.assertFalse(any("Dues active" in t for t in self.sent_texts()),
                         "the old separate dues nudge would say it twice")

    async def test_template_and_scheduled_starts(self):
        db.create_or_update_template(CHAT_ID, "park", "Park Game", location="Central Park")
        await self.start_template(self.msg("/start_template park", ADMIN_USER))
        note = self.notes()[-1]
        self.assertIn("'Park Game' (ID: 1): time, fee.", note)

        import check_reminders
        await check_reminders._auto_start_from_template(CHAT_ID, db.get_template(CHAT_ID, "park"))
        self.assertIn("'Park Game' (ID: 2): time, fee.", self.notes()[-1])

    async def test_web_and_rest_starts_through_the_mirror(self):
        from services import rollcalls as rc_svc
        from api.telegram_mirror import mirror_panel_to_telegram
        result = await rc_svc.start_rollcall(CHAT_ID, "Web Game", ADMIN_USER["id"], "Admin",
                                             location="Turf 3")
        await mirror_panel_to_telegram(CHAT_ID, result["rc_index"] + 1, force_new=True)
        self.assertEqual(len(self.notes()), 1)
        self.assertIn("'Web Game' (ID: 1): time, fee.", self.notes()[0])
        # A later mirror (a web vote) is a redraw, not an open.
        await mirror_panel_to_telegram(CHAT_ID, 1)
        self.assertEqual(len(self.notes()), 1)


class TestEveryOpenPathPostsTheNote(IntegrationBase):
    """Ratchet: each Telegram-facing place that opens a rollcall and posts
    its panel also posts the note (directly, or via the force_new mirror).
    A new open path that forgets would show an unset game with no hint."""

    OPENERS = re.compile(r"\b(start_rollcall|start_template|build_rollcall_from_template|add_rollcall)\(")

    def test_openers_post_the_note(self):
        exempt = {"services", "rollcall_manager.py", "models.py", "db.py", "api/auth.py"}
        missing = []
        for dirpath, _, files in os.walk(ROOT):
            for f in files:
                if not f.endswith(".py"):
                    continue
                path = os.path.join(dirpath, f)
                rel = os.path.relpath(path, ROOT)
                if rel.split(os.sep)[0] in exempt or rel in exempt:
                    continue
                src = open(path, encoding="utf-8").read()
                calls = [m for m in self.OPENERS.finditer(src)
                         if not src[max(0, m.start() - 4):m.start()].endswith("def ")]
                if calls and "post_setup_note" not in src and "force_new=True" not in src:
                    missing.append(rel)
        self.assertEqual(missing, [], "these open a rollcall without the setup note")
