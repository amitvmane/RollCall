"""Review taps don't ask Telegram "is this an admin?" before every tap.

An admin marking late arrivals / no-shows taps a dozen times in a row; each
tap used to call get_chat_member first, so each waited a Telegram round trip
before anything happened. bot_state.is_chat_admin now keeps a "yes" for a
minute (never a "no").
"""
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "rollCall"))


def _member(status):
    m = MagicMock()
    m.status = status
    return m


def _call(data, chat_id=-100, user_id=7):
    call = MagicMock()
    call.data = data
    call.id = "cbq"
    call.from_user.id = user_id
    call.message.chat.id = chat_id
    call.message.message_id = 55
    return call


class TestAdminCache(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        import bot_state
        bot_state.reset_admin_cache_for_tests()

    async def test_repeated_review_taps_ask_telegram_once(self):
        import bot_state
        import handlers.ghost as ghost_mod
        get_member = AsyncMock(return_value=_member("administrator"))
        mgr = MagicMock()
        mgr.get_admin_rights.return_value = True
        with patch.object(bot_state, "manager", mgr), \
             patch.object(bot_state.bot, "get_chat_member", new=get_member), \
             patch.object(ghost_mod, "bot") as gbot, \
             patch.object(ghost_mod, "get_rollcall_in_chat", return_value=None):
            gbot.answer_callback_query = AsyncMock()
            for _ in range(5):
                await ghost_mod.ghost_callback_handler(_call("ghost_tog_42_9"))
                await ghost_mod.late_fix_callback(_call("latefix_i_42"))
        self.assertEqual(get_member.await_count, 1)

    async def test_a_no_is_never_reused(self):
        """Someone made an admin a moment after a refusal isn't refused again."""
        import bot_state
        get_member = AsyncMock(side_effect=[_member("member"), _member("administrator")])
        mgr = MagicMock()
        mgr.get_admin_rights.return_value = True
        with patch.object(bot_state, "manager", mgr), \
             patch.object(bot_state.bot, "get_chat_member", new=get_member):
            self.assertFalse(await bot_state.is_chat_admin(-100, 7))
            self.assertTrue(await bot_state.is_chat_admin(-100, 7))
        self.assertEqual(get_member.await_count, 2)

    async def test_a_yes_expires(self):
        import bot_state
        get_member = AsyncMock(return_value=_member("creator"))
        mgr = MagicMock()
        mgr.get_admin_rights.return_value = True
        with patch.object(bot_state, "manager", mgr), \
             patch.object(bot_state.bot, "get_chat_member", new=get_member), \
             patch.object(bot_state.time, "monotonic", side_effect=[0, 30, 61]):
            for _ in range(3):
                self.assertTrue(await bot_state.is_chat_admin(-100, 7))
        self.assertEqual(get_member.await_count, 2)

    async def test_cached_per_chat_and_user(self):
        import bot_state
        get_member = AsyncMock(return_value=_member("administrator"))
        mgr = MagicMock()
        mgr.get_admin_rights.return_value = True
        with patch.object(bot_state, "manager", mgr), \
             patch.object(bot_state.bot, "get_chat_member", new=get_member):
            await bot_state.is_chat_admin(-100, 7)
            await bot_state.is_chat_admin(-100, 8)
            await bot_state.is_chat_admin(-200, 7)
        self.assertEqual(get_member.await_count, 3)


if __name__ == "__main__":
    unittest.main()
