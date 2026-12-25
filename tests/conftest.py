"""
conftest.py - pytest fixtures and module mocks applied before all tests.

All external dependencies (telebot, db, config) are mocked here so tests
run without a real Telegram token or database.
"""
import os as _os_hc
# The human check (services/human_check) is off for the suites that post guest
# votes and sign-in emails as plain HTTP calls; its own tests switch it on.
_os_hc.environ.setdefault("HUMAN_CHECK", "off")


import sys
from unittest.mock import MagicMock

# ---------------------------------------------------------------------------
# telebot – must be mocked before any rollCall module is imported
# ---------------------------------------------------------------------------
telebot_mock = MagicMock()
async_telebot_mock = MagicMock()
telebot_types_mock = MagicMock()
telebot_mock.async_telebot = async_telebot_mock
telebot_mock.TeleBot = MagicMock()
telebot_mock.types = telebot_types_mock
sys.modules["telebot"] = telebot_mock
sys.modules["telebot.async_telebot"] = async_telebot_mock
sys.modules["telebot.types"] = telebot_types_mock

# Make @bot.message_handler(...) an identity decorator so the actual
# async handler functions remain accessible on their respective handler modules.
def _message_handler_identity(*args, **kwargs):
    def decorator(func):
        return func
    return decorator

mock_bot_instance = MagicMock()
mock_bot_instance.message_handler.side_effect = _message_handler_identity
mock_bot_instance.callback_query_handler.side_effect = _message_handler_identity
async_telebot_mock.AsyncTeleBot.return_value = mock_bot_instance

# ---------------------------------------------------------------------------
# db
# ---------------------------------------------------------------------------
db_mock = MagicMock()
db_mock.atomic = lambda fn: fn          # transactions: integration_tests (a real database)
db_mock.create_rollcall.return_value = 1
db_mock.ensure_rollcall_stats.return_value = None
db_mock.update_rollcall.return_value = None
db_mock.add_or_update_user.return_value = None
db_mock.add_or_update_proxy_user.return_value = None
db_mock.delete_user_by_name.return_value = True
db_mock.delete_user_by_name.reset_mock = MagicMock()

db_mock.get_all_users.return_value = []
db_mock.get_proxy_users_by_status.return_value = []
db_mock.get_or_create_chat.return_value = {
    "shh_mode": False,
    "admin_rights": False,
    "timezone": "Asia/Calcutta",
    "absent_limit": 1,
    "ghost_tracking_enabled": True,
    "group_web_token": "testgrouptoken00000000000000000",
}
db_mock.get_rollcall_by_web_token.return_value = None
db_mock.get_chat_by_group_web_token.return_value = None
db_mock.get_ghost_count.return_value = 0
db_mock.increment_ghost_count.return_value = True
db_mock.reset_ghost_count.return_value = True
db_mock.get_ghost_leaderboard.return_value = []
db_mock.get_user_ghost_count_by_name.return_value = None
db_mock.mark_rollcall_absent_done.return_value = True
db_mock.get_unprocessed_rollcalls.return_value = []
db_mock.add_ghost_event.return_value = True
db_mock.get_rollcall_in_users.return_value = []
# Ghost review can also mark late drop-outs, so it reads the OUT list too.
# Without an explicit [], MagicMock's default makes `in_users + out_users`
# evaluate to a MagicMock that iterates empty — every ghost silently vanishes.
db_mock.get_rollcall_out_users.return_value = []
db_mock.get_active_rollcalls.return_value = []
db_mock.end_rollcall.return_value = None
db_mock.update_chat_settings.return_value = None
db_mock.get_rollcall.return_value = None


def _get_rollcall_in_chat(rollcall_id, chat_id):
    """Unit-test stand-in for db.get_rollcall_in_chat: whatever get_rollcall
    is mocked to return, treated as the asking chat's own unless it names a
    different chat. The real ownership rule runs against a real database in
    integration_tests/test_callback_chat_scope.py."""
    row = db_mock.get_rollcall(rollcall_id)
    if row is None:
        return {"id": rollcall_id, "chat_id": chat_id}
    if row.get("chat_id") not in (None, chat_id):
        return None
    return row


db_mock.get_rollcall_in_chat.side_effect = _get_rollcall_in_chat
db_mock.get_all_chat_ids.return_value = []
db_mock.load_ghost_selections.return_value = None
db_mock.save_ghost_selections.return_value = True
db_mock.get_ghost_count_by_proxy_name.return_value = 0
db_mock.get_game_closure.return_value = None
db_mock.has_ever_been_collector.return_value = False
db_mock.db_type = "sqlite"

# Identity-merge defaults: "nothing is merged" unless a test says otherwise —
# without this, MagicMock's default non-None return for get_identity_link
# would make every proxy name look like it has an active merge link.
db_mock.get_identity_link.return_value = None
db_mock.get_links_by_canonical.return_value = []
db_mock.list_identity_links.return_value = []
db_mock.get_all_proxy_names.return_value = []
db_mock.discard_identity_name.return_value = None
db_mock.undiscard_identity_name.return_value = False

sys.modules["db"] = db_mock

# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------
config_mock = MagicMock()
config_mock.TELEGRAM_TOKEN = "test_token"
config_mock.ADMINS = []
config_mock.DATABASE_URL = "sqlite:///:memory:"
config_mock.DEFAULT_ABSENT_LIMIT = 1
sys.modules["config"] = config_mock

# ---------------------------------------------------------------------------
# aiohttp (used by runner / check_reminders)
# ---------------------------------------------------------------------------
sys.modules["aiohttp"] = MagicMock()

# ---------------------------------------------------------------------------
# check_reminders
# ---------------------------------------------------------------------------
check_reminders_mock = MagicMock()
check_reminders_mock.start = MagicMock()
# services.templates.next_open(): no next opening, not a MagicMock in a payload
check_reminders_mock.next_occurrence_datetime = MagicMock(return_value=None)
sys.modules["check_reminders"] = check_reminders_mock


# bot_state.is_chat_admin keeps a "yes, admin" for a minute; a test that
# mocks get_chat_member to say something else must not see an earlier test's.
import pytest as _pytest_admin_cache  # noqa: E402


@_pytest_admin_cache.fixture(autouse=True)
def _reset_admin_cache():
    bs = sys.modules.get("bot_state")
    if bs is not None and hasattr(bs, "reset_admin_cache_for_tests"):
        bs.reset_admin_cache_for_tests()
    yield
