"""
Tag-post GIFs chosen by the bot owner (services/tag_gifs, /gifs, web owner
page): ONE list for late players and no-shows alike (owner's choice,
2026-12-15), stored in system_config. The post after the game review is the
caption of one GIF picked at random from the switched-on ones; nothing on →
plain text. Owner only (config.ADMINS), private chat only. Real SQLite, real
handlers, mocked Telegram.
"""
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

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

    def only_on(self, ref):
        """Switch every GIF off except `ref` (added if missing)."""
        if not any(e["ref"] == ref for e in tag_gifs.listing()):
            tag_gifs.add(ref, "", OWNER["id"])
        for e in tag_gifs.listing():
            tag_gifs.set_on(e["id"], e["ref"] == ref)

    def refs(self):
        return [e["ref"] for e in tag_gifs.listing()]

    def dm(self, text, user=OWNER):
        m = make_message(text, user, chat_id=user["id"])
        m.chat.type = "private"
        return m

    def dm_call(self, data, user=OWNER):
        c = make_call(data, user, chat_id=user["id"])
        c.message.chat.type = "private"
        return c


class TestList(_Base):

    def test_defaults_are_the_owners_original_picks(self):
        self.assertEqual(self.refs(), list(late_svc.LATE_GIFS))
        self.assertIn(tag_gifs.pick(), late_svc.LATE_GIFS)

    def test_add_switch_off_remove(self):
        e = tag_gifs.add(URL, "Ghost", OWNER["id"])
        self.only_on(URL)
        self.assertEqual(tag_gifs.pick(), URL)
        tag_gifs.set_on(e["id"], False)
        self.assertIsNone(tag_gifs.pick(), "switched off is never picked; nothing on → None")
        self.assertEqual(len(tag_gifs.listing()), len(late_svc.LATE_GIFS) + 1, "kept while off")
        tag_gifs.remove(e["id"])
        self.assertNotIn(URL, self.refs())

    def test_picks_at_random_among_the_switched_on(self):
        on = {late_svc.LATE_GIFS[0], late_svc.LATE_GIFS[1]}
        for e in tag_gifs.listing():
            tag_gifs.set_on(e["id"], e["ref"] in on)
        self.assertEqual({tag_gifs.pick() for _ in range(200)}, on,
                         "only switched-on GIFs, and each of them")

    def test_refuses_bad_links_duplicates_and_a_full_list(self):
        from exceptions import incorrectParameter
        for bad in ("http://x.com/a.gif", "javascript:alert(1)", "https://a b.gif", "", "nope"):
            with self.assertRaises(incorrectParameter, msg=bad):
                tag_gifs.add(bad, "", OWNER["id"])
        tag_gifs.add(URL, "", OWNER["id"])
        with self.assertRaises(incorrectParameter):
            tag_gifs.add(URL, "", OWNER["id"])
        for i in range(tag_gifs.MAX_GIFS - len(tag_gifs.listing())):
            tag_gifs.add(f"https://x.example/{i}.gif", "", OWNER["id"])
        with self.assertRaises(incorrectParameter):
            tag_gifs.add("https://x.example/full.gif", "", OWNER["id"])

    def test_ids_are_never_reused(self):
        a = tag_gifs.add(URL, "", OWNER["id"])
        tag_gifs.remove(a["id"])
        b = tag_gifs.add(URL, "", OWNER["id"])
        self.assertGreater(b["id"], a["id"])

    def test_two_list_data_from_before_the_merge_reads_as_one_list(self):
        old = {"next_id": 12,
               "late": [{"id": 1, "ref": late_svc.LATE_GIFS[0], "label": "", "on": True}],
               "noshow": [{"id": 11, "ref": URL, "label": "Ghost", "on": False},
                          {"id": 9, "ref": late_svc.LATE_GIFS[0], "label": "dup", "on": True}]}
        db.set_system_config("tag_gifs", json.dumps(old))
        self.assertEqual([e["id"] for e in tag_gifs.listing()], [1, 11], "merged, duplicate dropped")
        self.assertEqual(tag_gifs.add("https://x.example/new.gif", "", OWNER["id"])["id"], 12)


class TestTagPost(_Base):

    async def test_late_and_no_show_together_get_exactly_one_gif(self):
        self.only_on(URL)
        await self._done(late=[A], ghosts=[C])
        bot = get_mock_bot()
        self.assertEqual(bot.send_animation.call_count, 1, "one GIF per post, never two")
        self.assertEqual(bot.send_animation.call_args.args[1], URL)
        cap = bot.send_animation.call_args.kwargs["caption"]
        self.assertIn("⏰ Late", cap)
        self.assertIn("👻 No-show", cap)

    async def test_no_shows_alone_get_a_gif_from_the_same_list(self):
        self.only_on(URL)
        await self._done(ghosts=[C])
        self.assertEqual(get_mock_bot().send_animation.call_args.args[1], URL)

    async def test_late_alone_gets_a_gif_from_the_same_list(self):
        self.only_on(URL)
        await self._done(late=[A])
        self.assertEqual(get_mock_bot().send_animation.call_args.args[1], URL)

    async def test_nothing_switched_on_is_plain_text(self):
        for e in tag_gifs.listing():
            tag_gifs.set_on(e["id"], False)
        await self._done(late=[A], ghosts=[C])
        self.assertEqual(get_mock_bot().send_animation.call_count, 0)
        self.assertEqual(len(self._tag_posts()), 1)

    async def test_nobody_late_or_missing_gets_no_post_and_no_gif(self):
        await self._done()
        self.assertEqual(get_mock_bot().send_animation.call_count, 0)
        self.assertEqual(self._tag_posts(), [])


class TestTelegram(_Base):

    async def test_only_the_owner_in_private(self):
        from handlers.owner_gifs import gifs_cmd
        await gifs_cmd(self.dm("/gifs", STRANGER))
        self.assertIn("Only the bot owner", self.sent_texts()[-1])
        await gifs_cmd(self.msg("/gifs", OWNER))                 # in the group
        self.assertIn("private chat", self.sent_texts()[-1])
        await gifs_cmd(self.dm("/gifs"))
        self.assertIn("Tag-post GIFs", self.sent_texts()[-1])
        self.assertIn("late players and no-shows alike", self.sent_texts()[-1])

    async def test_send_a_gif_and_add_it(self):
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
        before = len(tag_gifs.listing())
        await gifs_callback(self.dm_call("gifadd:y:4242", STRANGER))
        self.assertEqual(len(tag_gifs.listing()), before, "a stranger's tap adds nothing")
        await gifs_callback(self.dm_call("gifadd:y:4242"))
        e = tag_gifs.listing()[-1]
        self.assertEqual((e["ref"], e["label"], e["on"]), (FILE_ID, "Casper", True))
        await gifs_callback(self.dm_call("gifadd:y:4242"))
        self.assertEqual(len(tag_gifs.listing()), before + 1, "a prompt adds once")

    async def test_dont_add(self):
        from handlers.owner_gifs import owner_sent_gif, gifs_callback
        m = self.dm("")
        m.animation = SimpleNamespace(file_id=FILE_ID)
        m.caption = None
        get_mock_bot().send_message.side_effect = lambda *a, **k: SimpleNamespace(message_id=4343)
        await owner_sent_gif(m)
        await gifs_callback(self.dm_call("gifadd:x:4343"))
        self.assertNotIn(FILE_ID, self.refs())

    async def test_switch_off_and_remove_from_the_list(self):
        from handlers.owner_gifs import gifs_callback
        e = tag_gifs.add(URL, "", OWNER["id"])
        await gifs_callback(self.dm_call(f"gifs:t:{e['id']}"))
        self.assertFalse(tag_gifs.get(e["id"])["on"])
        await gifs_callback(self.dm_call(f"gifs:d:{e['id']}", STRANGER))
        self.assertIn(URL, self.refs())
        await gifs_callback(self.dm_call(f"gifs:d:{e['id']}"))
        self.assertNotIn(URL, self.refs())

    async def test_add_by_link_only_if_telegram_can_show_it(self):
        from handlers.owner_gifs import gifs_cmd
        bot = get_mock_bot()
        bot.send_animation.side_effect = RuntimeError("wrong file identifier/HTTP URL specified")
        await gifs_cmd(self.dm(f"/gifs add {URL} Ghosty"))
        self.assertNotIn(URL, self.refs())
        self.assertIn("couldn't use that link", self.sent_texts()[-1])
        bot.send_animation.side_effect = None
        await gifs_cmd(self.dm(f"/gifs add {URL} Ghosty"))
        self.assertEqual(tag_gifs.listing()[-1]["label"], "Ghosty")

    async def test_the_old_two_list_wording_still_works(self):
        from handlers.owner_gifs import gifs_cmd
        await gifs_cmd(self.dm(f"/gifs add noshow {URL} Boo"))
        last = tag_gifs.listing()[-1]
        self.assertEqual((last["ref"], last["label"]), (URL, "Boo"))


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
        r = self.client.post("/api/v1/web/owner/gifs", headers=self._h(STRANGER["id"]), json={"url": URL})
        self.assertEqual(r.status_code, 403)
        self.assertNotIn(URL, self.refs())

    def test_add_switch_remove(self):
        h = self._h(OWNER["id"])
        r = self.client.post("/api/v1/web/owner/gifs", headers=h, json={"url": URL, "label": "G"})
        self.assertEqual(r.status_code, 200, r.text)
        gid = r.json()["id"]
        self.assertEqual(get_mock_bot().send_animation.call_args.args[:2], (OWNER["id"], URL),
                         "previewed to the owner first")
        gifs = self.client.get("/api/v1/web/owner/gifs", headers=h).json()["gifs"]
        self.assertEqual(gifs[-1], {"id": gid, "name": "G", "url": URL, "on": True})
        self.client.post(f"/api/v1/web/owner/gifs/{gid}/on", headers=h, json={"on": False})
        self.assertFalse(tag_gifs.get(gid)["on"])
        self.assertEqual(self.client.delete(f"/api/v1/web/owner/gifs/{gid}", headers=h).status_code, 200)
        self.assertNotIn(URL, self.refs())

    def test_a_link_telegram_cant_use_is_not_added(self):
        get_mock_bot().send_animation.side_effect = RuntimeError("wrong file identifier/HTTP URL specified")
        r = self.client.post("/api/v1/web/owner/gifs", headers=self._h(OWNER["id"]), json={"url": URL})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertNotIn(URL, self.refs())


class TestPreviewReason(_Base):

    def test_says_open_a_chat_when_the_owner_never_did(self):
        self.assertIn("send /start", tag_gifs.preview_failed_reason(RuntimeError("Bad Request: chat not found")))
        self.assertIn("couldn't use that link",
                      tag_gifs.preview_failed_reason(RuntimeError("wrong file identifier/HTTP URL specified")))
