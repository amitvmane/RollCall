"""
"+1" is a place on the list, not a person (owner, 2026-12-28): the bot asks for
the guest's name instead of filing it. What follows the name is a note only.
"""
from types import SimpleNamespace
from unittest.mock import patch

import db
from exceptions import incorrectParameter
from helpers import ADMIN_USER, CHAT_ID, get_mock_bot
from rollcall_manager import manager
from services import identity, proxy as proxy_svc
from test_data_audit_legacy import LegacyGroup

BY = (ADMIN_USER["id"], "Admin")


class TestGuestNeedsAName(LegacyGroup):

    async def _open(self):
        await self.start_rc("Turf")
        return manager.get_rollcalls(CHAT_ID)[-1]

    async def _say(self, text, **more):
        bot = get_mock_bot()
        bot.send_message.reset_mock()
        m = self.msg(text, ADMIN_USER)
        for k, v in more.items():
            setattr(m, k, v)
        await {"/sif": self.set_in_for, "/sof": self.set_out_for, "/smf": self.set_maybe_for}[text.split()[0]](m)
        return "\n".join(c.args[1] for c in bot.send_message.call_args_list)

    async def test_every_way_of_adding_asks_for_the_name(self):
        rc = await self._open()
        for typed in ("+1", "+2", "+1 Tariq", "+ 1", "Guest", "friend 2", "7", "(", "Mohn+2", "Mohn's friend",
                      "friend of Mohn"):
            for add in (proxy_svc.set_in_for, proxy_svc.set_out_for, proxy_svc.set_maybe_for):
                for who in (True, False):
                    with self.assertRaises(incorrectParameter) as e:
                        await add(CHAT_ID, *BY, typed, "Tariq", allow_member=who)
                    self.assertIn("e.g. Raju.", str(e.exception))
        self.assertEqual(rc.allNames, [])

    async def test_on_telegram_the_reply_shows_how(self):
        rc = await self._open()
        self.assertEqual(await self._say("/sif +1 Tariq"),
                         "Please add each guest by their own name instead of '+1', e.g. /sif Raju. "
                         "No need to say whose guest it is: the bot notes who added them.")
        self.assertIn("e.g. /sof Raju.", await self._say("/sof Mohn+2"))
        self.assertIn("e.g. /smf Raju.", await self._say("/smf ( Raju K)"))
        self.assertEqual(rc.allNames, [])

    async def test_someone_picked_whom_the_bot_has_not_seen_keeps_their_name(self):
        """No username and never seen here: their id was taken for a guest name."""
        db.upsert_chat_member(CHAT_ID, 987654322, "Omar", None)
        db.mark_member_inactive(CHAT_ID, 987654322)                     # was here, left the group
        rc = await self._open()
        for uid, name in ((987654321, "Ravi"), (987654322, "Omar")):
            for cmd in ("/sif", "/sof", "/smf"):
                pick = SimpleNamespace(type="text_mention", offset=5, length=4,
                                       user=SimpleNamespace(id=uid, first_name=name))
                self.assertNotIn(str(uid), await self._say(f"{cmd} {name} late", entities=[pick]))
                on = {"/sif": rc.inList, "/sof": rc.outList, "/smf": rc.maybeList}[cmd]
                self.assertIn((name, "late"), [(u.name, u.comment) for u in on])

    async def test_a_note_stays_a_note(self):
        rc = await self._open()
        await self._say("/sif Tariq +1 of Mohn")
        for name in ("Friendly Joe", "आदित्य"):
            await proxy_svc.set_in_for(CHAT_ID, *BY, name, allow_member=True)
        self.assertEqual([(u.name, u.comment or "") for u in rc.inList],
                         [("Tariq", "+1 of Mohn"), ("Friendly Joe", ""), ("आदित्य", "")])

    async def test_a_members_name_asks_which_of_the_two(self):
        db.upsert_chat_member(CHAT_ID, 7001, "Carol Smith", "cs")
        rc = await self._open()
        self.assertEqual(await self._say("/sif carol"),
                         "There is a member called Carol Smith. If you mean them, send /sif @username (type @ and "
                         "pick them). If it's someone else, add more of their name, e.g. /sif carol K.")
        self.assertEqual(rc.allNames, [])
        await self._say("/sif @cs")                                     # the member
        await proxy_svc.set_in_for(CHAT_ID, *BY, "Carol K", allow_member=True)   # someone else
        self.assertEqual([u.user_id for u in rc.inList], [7001, "Carol K"])

    async def test_a_member_without_a_username_is_picked_from_the_list(self):
        db.upsert_chat_member(CHAT_ID, 7002, "Zoë Lee", None)
        rc = await self._open()
        picked = SimpleNamespace(type="text_mention", offset=5, length=7, user=SimpleNamespace(id=7002))
        await self._say("/sif Zoë Lee late", entities=[picked])
        self.assertEqual([(u.user_id, u.comment) for u in rc.inList], [(7002, "late")])

    async def test_a_name_an_admin_settled_is_not_asked_about(self):
        db.upsert_chat_member(CHAT_ID, 7001, "Carol", "cs")
        rc = await self._open()
        self.assertIn("a member called Carol", await self._say("/sif Carol"))
        identity.mark_standalone(CHAT_ID, "Carol", admin_user_id=1, admin_name="Admin")
        await self._say("/sif Carol")
        self.assertEqual([u.user_id for u in rc.inList], ["Carol"])
        identity.link_identities(CHAT_ID, "Caz", canonical_user_id=7001, admin_user_id=1, admin_name="Admin")
        db.upsert_chat_member(CHAT_ID, 7003, "Caz", None)
        await self._say("/sif Caz")
        self.assertEqual([u.name for u in rc.inList], ["Carol", "Caz"])

    async def test_a_regular_guest_with_part_of_a_members_name_is_not_asked_about(self):
        rc = await self._open()
        await self._say("/sif Carol")
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        db.upsert_chat_member(CHAT_ID, 7001, "Carol Smith", "cs")
        rc = await self._open()
        await self._say("/sif carol")
        self.assertEqual([u.user_id for u in rc.inList], ["Carol"])

    async def test_one_already_on_the_list_can_still_be_moved(self):
        rc = await self._open()
        with patch.object(proxy_svc, "_check_guest_name"):              # filed by an older build
            await proxy_svc.set_in_for(CHAT_ID, *BY, "+1")
        await self._say("/sof +1")
        self.assertEqual(([u.name for u in rc.inList], [u.name for u in rc.outList]), ([], ["+1"]))

    async def test_no_warning_about_someone_elses_no_shows_first(self):
        await self._open()
        for _ in range(5):
            db.increment_ghost_count(CHAT_ID, -1, "+1", proxy_name="+1")
        with patch.object(manager, "get_ghost_tracking_enabled", return_value=True):
            said = await self._say("/sif +1")
        self.assertIn("own name", said)
        self.assertNotIn("Warning", said)
