"""
Tag-post GIFs chosen by the bot owner (services/tag_gifs, /gifs, web owner
page): ⏰ late and 👻 no-show lists, stored in system_config. The post after
the game review rides on a no-show GIF when anyone ghosted, else a late GIF
when anyone was late; nothing switched on → plain text. Owner only
(config.ADMINS), private chat only. Real SQLite, real handlers, mocked
Telegram.
"""
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

import db
from helpers import ADMIN_USER, USERS, make_message, make_call
from mock_helpers import get_mock_bot
from services import late_arrivals as late_svc, tag_gifs
from test_late_arrivals import _Review, A, C

OWNER = ADMIN_USER
STRANGER = USERS[5]
FILE_ID = "CgACAgQAAxkBAAIBQ2Z0ghostgif_FAKEfileID_1234567890"
URL = "https://media.giphy.com/media/ghostTEST123/giphy.gif"
BOT_TOKEN = "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"


class _Base(_Review):

    def setUp(self):
        super().setUp()
        self.enterContext(patch("config.ADMINS", [OWNER["id"]]))
        # system_config survives the per-test reset: start from the defaults
        # and leave them for whichever test runs next (late GIF tests).
        self._clear_gifs()
        self.addCleanup(self._clear_gifs)

    @staticmethod
    def _clear_gifs():
        with db._cursor(commit=True) as cur:
            cur.execute(f"DELETE FROM system_config WHERE key = {db.ph()}", ("tag_gifs",))

    async def _done(self, late=(), ghosts=()):
        await self._game()
        await self._tap(f"ghost_yes_{self.rc_id}")
        for u in late:
            await self._tap(f"ghost_late_{self.rc_id}_{u['id']}")
        for u in ghosts:
            await self._tap(f"ghost_tog_{self.rc_id}_{u['id']}")
        await self._tap(f"ghost_done_{self.rc_id}")

    def dm(self, text, user=OWNER):
        m = make_message(text, user, chat_id=user["id"])
        m.chat.type = "private"
        return m

    def dm_call(self, data, user=OWNER):
        c = make_call(data, user, chat_id=user["id"])
        c.message.chat.type = "private"
        return c


class TestLists(_Base):

    def test_defaults_are_the_owners_late_picks_and_no_no_show_gifs(self):
        lists = tag_gifs.listing()
        self.assertEqual([e["ref"] for e in lists["late"]], list(late_svc.LATE_GIFS))
        self.assertEqual(lists["noshow"], [])
        self.assertIsNone(tag_gifs.pick("noshow"))

    def test_add_switch_off_remove(self):
        e = tag_gifs.add("noshow", URL, "Ghost", OWNER["id"])
        self.assertEqual(tag_gifs.pick("noshow"), URL)
        tag_gifs.set_on(e["id"], False)
        self.assertIsNone(tag_gifs.pick("noshow"), "switched off is never picked")
        self.assertEqual(len(tag_gifs.listing()["noshow"]), 1, "kept while off")
        tag_gifs.remove(e["id"])
        self.assertEqual(tag_gifs.listing()["noshow"], [])
        # Changing anything kept the late defaults
        self.assertEqual(len(tag_gifs.listing()["late"]), len(late_svc.LATE_GIFS))

    def test_refuses_bad_links_duplicates_and_a_full_list(self):
        from exceptions import incorrectParameter
        for bad in ("http://x.com/a.gif", "javascript:alert(1)", "https://a b.gif", "", "nope"):
            with self.assertRaises(incorrectParameter, msg=bad):
                tag_gifs.add("noshow", bad, "", OWNER["id"])
        with self.assertRaises(incorrectParameter):
            tag_gifs.add("whatever", URL, "", OWNER["id"])
        tag_gifs.add("ghost", URL, "", OWNER["id"])          # "ghost" means the no-show list
        with self.assertRaises(incorrectParameter):
            tag_gifs.add("noshow", URL, "", OWNER["id"])
        for i in range(tag_gifs.MAX_PER_KIND - 1):
            tag_gifs.add("noshow", f"https://x.example/{i}.gif", "", OWNER["id"])
        with self.assertRaises(incorrectParameter):
            tag_gifs.add("noshow", "https://x.example/full.gif", "", OWNER["id"])

    def test_ids_are_never_reused(self):
        a = tag_gifs.add("noshow", URL, "", OWNER["id"])
        tag_gifs.remove(a["id"])
        b = tag_gifs.add("noshow", URL, "", OWNER["id"])
        self.assertGreater(b["id"], a["id"])


class TestTagPost(_Base):

    async def test_a_no_show_gets_the_owners_no_show_gif(self):
        tag_gifs.add("noshow", URL, "Ghost", OWNER["id"])
        await self._done(late=[A], ghosts=[C])
        anim = get_mock_bot().send_animation.call_args
        self.assertEqual(anim.args[1], URL, "someone ghosted → a no-show GIF, even with a late player")
        self.assertIn("👻 No-show", anim.kwargs["caption"])

    async def test_late_only_gets_a_late_gif(self):
        tag_gifs.add("noshow", URL, "Ghost", OWNER["id"])
        await self._done(late=[A])
        self.assertIn(get_mock_bot().send_animation.call_args.args[1], late_svc.LATE_GIFS)

    async def test_nothing_switched_on_is_plain_text(self):
        for e in tag_gifs.listing()["late"]:
            tag_gifs.set_on(e["id"], False)
        await self._done(late=[A], ghosts=[C])
        self.assertEqual(get_mock_bot().send_animation.call_count, 0)
        self.assertEqual(len(self._tag_posts()), 1)


class TestTelegram(_Base):

    async def test_only_the_owner_in_private(self):
        from handlers.owner_gifs import gifs_cmd
        await gifs_cmd(self.dm("/gifs", STRANGER))
        self.assertIn("Only the bot owner", self.sent_texts()[-1])
        await gifs_cmd(self.msg("/gifs", OWNER))                 # in the group
        self.assertIn("private chat", self.sent_texts()[-1])
        await gifs_cmd(self.dm("/gifs"))
        self.assertIn("Tag-post GIFs", self.sent_texts()[-1])

    async def test_send_a_gif_pick_a_list(self):
        from handlers.owner_gifs import owner_sent_gif, gifs_callback, _is_owner_gif
        m = self.dm("")
        m.text = None
        m.animation = SimpleNamespace(file_id=FILE_ID)
        m.caption = "Casper"
        self.assertTrue(_is_owner_gif(m))
        s = self.dm("", STRANGER)
        s.animation = SimpleNamespace(file_id=FILE_ID)
        self.assertFalse(_is_owner_gif(s), "a stranger's GIF is ignored")
        get_mock_bot().send_message.side_effect = lambda *a, **k: SimpleNamespace(message_id=4242)
        await owner_sent_gif(m)
        await gifs_callback(self.dm_call("gifadd:noshow:4242", STRANGER))
        self.assertEqual(tag_gifs.listing()["noshow"], [], "a stranger's tap adds nothing")
        await gifs_callback(self.dm_call("gifadd:noshow:4242"))
        e = tag_gifs.listing()["noshow"][0]
        self.assertEqual((e["ref"], e["label"], e["on"]), (FILE_ID, "Casper", True))
        await gifs_callback(self.dm_call("gifadd:late:4242"))
        self.assertEqual(len(tag_gifs.listing()["noshow"]), 1, "a prompt adds once")

    async def test_switch_off_and_remove_from_the_list(self):
        from handlers.owner_gifs import gifs_callback
        e = tag_gifs.add("noshow", URL, "", OWNER["id"])
        await gifs_callback(self.dm_call(f"gifs:t:{e['id']}"))
        self.assertFalse(tag_gifs.get(e["id"])["on"])
        await gifs_callback(self.dm_call(f"gifs:d:{e['id']}", STRANGER))
        self.assertEqual(len(tag_gifs.listing()["noshow"]), 1)
        await gifs_callback(self.dm_call(f"gifs:d:{e['id']}"))
        self.assertEqual(tag_gifs.listing()["noshow"], [])

    async def test_add_by_link_only_if_telegram_can_show_it(self):
        from handlers.owner_gifs import gifs_cmd
        bot = get_mock_bot()
        bot.send_animation.side_effect = RuntimeError("wrong file identifier/HTTP URL specified")
        await gifs_cmd(self.dm(f"/gifs add noshow {URL} Ghosty"))
        self.assertEqual(tag_gifs.listing()["noshow"], [])
        self.assertIn("couldn't use that link", self.sent_texts()[-1])
        bot.send_animation.side_effect = None
        await gifs_cmd(self.dm(f"/gifs add noshow {URL} Ghosty"))
        self.assertEqual(tag_gifs.listing()["noshow"][0]["label"], "Ghosty")


class TestWeb(_Base):

    def setUp(self):
        super().setUp()
        from api.main import app
        from api.rate_limit import reset_buckets_for_tests
        reset_buckets_for_tests()
        self.client = TestClient(app)
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": BOT_TOKEN}))

    def _h(self, uid):
        from api.identity import issue_identity_token
        return {"X-Identity-Token": issue_identity_token(uid)}

    def test_owner_only(self):
        self.assertEqual(self.client.get("/api/v1/web/owner/gifs", headers=self._h(STRANGER["id"])).status_code, 403)
        r = self.client.post("/api/v1/web/owner/gifs", headers=self._h(STRANGER["id"]),
                             json={"kind": "noshow", "url": URL})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(tag_gifs.listing()["noshow"], [])

    def test_add_switch_remove(self):
        h = self._h(OWNER["id"])
        r = self.client.post("/api/v1/web/owner/gifs", headers=h, json={"kind": "noshow", "url": URL, "label": "G"})
        self.assertEqual(r.status_code, 200, r.text)
        gid = r.json()["id"]
        self.assertEqual(get_mock_bot().send_animation.call_args.args[:2], (OWNER["id"], URL),
                         "previewed to the owner first")
        lists = self.client.get("/api/v1/web/owner/gifs", headers=h).json()
        self.assertEqual(lists["noshow"][0], {"id": gid, "name": "G", "url": URL, "on": True})
        self.client.post(f"/api/v1/web/owner/gifs/{gid}/on", headers=h, json={"on": False})
        self.assertFalse(tag_gifs.get(gid)["on"])
        self.assertEqual(self.client.delete(f"/api/v1/web/owner/gifs/{gid}", headers=h).status_code, 200)
        self.assertEqual(tag_gifs.listing()["noshow"], [])

    def test_a_link_telegram_cant_use_is_not_added(self):
        get_mock_bot().send_animation.side_effect = RuntimeError("wrong file identifier/HTTP URL specified")
        r = self.client.post("/api/v1/web/owner/gifs", headers=self._h(OWNER["id"]),
                             json={"kind": "noshow", "url": URL})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(tag_gifs.listing()["noshow"], [])


class TestPreviewReason(_Base):

    def test_says_open_a_chat_when_the_owner_never_did(self):
        self.assertIn("send /start", tag_gifs.preview_failed_reason(RuntimeError("Bad Request: chat not found")))
        self.assertIn("couldn't use that link",
                      tag_gifs.preview_failed_reason(RuntimeError("wrong file identifier/HTTP URL specified")))
