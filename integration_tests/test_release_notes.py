"""Release notes (services/release_notes.py, 2026-12-02): every group hears
about a NEW version once, after the deploy — never on a fix to the same
version, a restart or a rollback — and the web page shows the live version."""
import json
import os
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import db
from helpers import IntegrationBase

KEY = "release_announced_version"


def _versions(*entries):
    """A temporary version.json; the LAST "Y" entry is the live one."""
    f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump([{"Version": v, "Description": f"{v} — Notes for {v}", "DeployedOnProd": y,
                "DeployedDatetime": "02-12-2026 11:30 IST"} for v, y in entries], f)
    f.close()
    return f.name


class TestReleaseAnnouncement(IntegrationBase):

    def setUp(self):
        super().setUp()
        from services import release_notes
        self.rn = release_notes
        self._files = []
        with db._cursor(commit=True) as c:
            ph = "%s" if db.db_type == "postgresql" else "?"
            c.execute(f"DELETE FROM system_config WHERE key = {ph}", (KEY,))
        # Two Telegram groups, a private chat, a web-only group.
        from identity_space import LOCAL_CHAT_BASE
        self.groups = [-1001, -1002]
        for cid in self.groups + [555, LOCAL_CHAT_BASE - 3]:
            db.get_or_create_chat(cid)

    def tearDown(self):
        for f in self._files:
            os.unlink(f)
        super().tearDown()

    def _live(self, *entries):
        path = _versions(*entries)
        self._files.append(path)
        return patch.object(self.rn, "VERSION_FILE", path)

    async def _deploy(self, *entries, env=None):
        bot = MagicMock()
        bot.send_message = AsyncMock()
        with self._live(*entries), patch.dict(os.environ, env or {"RELEASE_ANNOUNCE": "on"}):
            result = await self.rn.announce_new_release(bot, [42], gap_seconds=0)
        return result, bot

    def _sent_to(self, bot):
        return [c.args[0] for c in bot.send_message.call_args_list]

    async def test_first_run_records_without_posting(self):
        # The release live when this ships was already announced by hand.
        result, bot = await self._deploy((11.1, "N"), (11.2, "Y"))
        self.assertIsNone(result)
        bot.send_message.assert_not_called()
        self.assertEqual(db.get_system_config(KEY), "11.2")

    async def test_new_version_posted_once_to_telegram_groups_only(self):
        db.set_system_config(KEY, "11.2")
        result, bot = await self._deploy((11.2, "N"), (11.3, "Y"))
        self.assertEqual(result["sent"], len(self.groups) + self._other_groups())
        sent = self._sent_to(bot)
        for g in self.groups:
            self.assertIn(g, sent)
        self.assertNotIn(555, sent, "no private chats")
        from identity_space import is_local_chat
        self.assertFalse([c for c in sent if isinstance(c, int) and is_local_chat(c)], "no web-only groups")
        self.assertIn(42, sent, "the owner hears how it went")
        text = bot.send_message.call_args_list[0].args[1]
        self.assertIn("11.3 — Notes for 11.3", text)
        self.assertIn("Released 2 December 2026", text)
        self.assertEqual(db.get_system_config(KEY), "11.3")
        # Restart / reconnect: nothing again.
        result, bot = await self._deploy((11.2, "N"), (11.3, "Y"))
        self.assertIsNone(result)
        bot.send_message.assert_not_called()

    def _other_groups(self):
        """Groups other tests in this DB left behind count too."""
        return len([c for c in self.rn.target_chats() if c not in self.groups])

    async def test_fix_to_same_version_and_rollback_post_nothing(self):
        db.set_system_config(KEY, "11.3")
        for entries in [((11.3, "Y"),), ((11.2, "Y"), (11.3, "N"))]:
            result, bot = await self._deploy(*entries)
            self.assertIsNone(result)
            bot.send_message.assert_not_called()
        self.assertEqual(db.get_system_config(KEY), "11.3")

    async def test_switched_off(self):
        db.set_system_config(KEY, "11.2")
        result, bot = await self._deploy((11.3, "Y"), env={"RELEASE_ANNOUNCE": "off"})
        self.assertIsNone(result)
        bot.send_message.assert_not_called()
        self.assertEqual(db.get_system_config(KEY), "11.2", "off doesn't use up the announcement")

    async def test_refused_group_counted_and_the_rest_still_posted(self):
        db.set_system_config(KEY, "11.2")
        bot = MagicMock()

        async def send(cid, text):
            if cid == self.groups[0]:
                raise Exception("Forbidden: bot was kicked from the group chat")
        bot.send_message = AsyncMock(side_effect=send)
        with self._live((11.3, "Y")):
            result = await self.rn.announce_new_release(bot, [42], gap_seconds=0)
        self.assertEqual(result["failed"], 1)
        self.assertIn(self.groups[1], self._sent_to(bot))

    def test_unreadable_version_file_announces_nothing(self):
        db.set_system_config(KEY, "11.2")
        with patch.object(self.rn, "VERSION_FILE", "/nonexistent/version.json"):
            self.assertIsNone(self.rn.claim_new_release())
            self.assertEqual(self.rn.web_payload(), {"available": False})


class TestWebRelease(IntegrationBase):

    def test_route_shows_the_live_version_to_anyone(self):
        from fastapi.testclient import TestClient
        from api.main import app
        from api.rate_limit import reset_buckets_for_tests
        reset_buckets_for_tests()
        r = TestClient(app).get("/api/v1/web/release")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        live = json.load(open(os.path.join(os.path.dirname(db.__file__), "version.json")))
        live = [e for e in live if e.get("DeployedOnProd") == "Y"][-1]
        self.assertTrue(body["available"])
        self.assertEqual(body["version"], str(live["Version"]))
        self.assertTrue(body["text"].startswith(str(live["Version"])))
