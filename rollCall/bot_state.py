"""
Shared bot instance, in-memory state, and lightweight helper functions.
All handler modules import from here — nothing else should create a second bot instance.
"""
import os
import logging
import asyncio
import time
from datetime import datetime
from typing import Optional

from telebot.async_telebot import AsyncTeleBot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

from config import TELEGRAM_TOKEN
from exceptions import (
    rollCallNotStarted, insufficientPermissions, parameterMissing, incorrectParameter,
    duplicateProxy, alreadyInList, repeatlyName, timeError, amountOfRollCallsReached, rollCallAlreadyStarted,
    duesGameAlreadyClosed, duesNothingToClose, databaseError, rateLimited,
)
from models import RollCall, User
from rollcall_manager import manager
# Re-exported for backward compat — all existing `from bot_state import
# _esc_md` call sites keep working. The actual implementation lives in
# utils/text.py (dependency-free) so the services layer can use it without
# importing bot_state (which constructs AsyncTeleBot on import).
from utils.text import esc_md as _esc_md
from utils.text import callback_key, split_for_telegram

# Exceptions whose str(e) is a curated user-facing message — safe to expose
# directly. Anything outside this set is treated as an internal error.
_USER_FACING_EXCEPTIONS = (
    rollCallNotStarted, insufficientPermissions, parameterMissing, incorrectParameter,
    duplicateProxy, alreadyInList, repeatlyName, timeError, amountOfRollCallsReached, rollCallAlreadyStarted,
    duesGameAlreadyClosed, duesNothingToClose, rateLimited,
    # databaseError's message is deliberately generic ("couldn't save that —
    # try again"); the driver error is logged at the raise site, never here.
    databaseError,
)

logging.basicConfig(
    format='%(asctime)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
import chat_outbox as _chat_outbox_for_logs  # noqa: E402
_chat_outbox_for_logs.install_log_filter()   # web-only refusals aren't failures

# ── Bot instance & paths ──────────────────────────────────────────────────────

bot = AsyncTeleBot(token=TELEGRAM_TOKEN)

# Every message the bot posts — any command, background job or web action —
# goes through one telebot function; pace it there so a burst (ten scheduled
# commands firing in the same second) is waited out in order, not lost.
try:
    import telebot.asyncio_helper as _tg_helper
    import chat_outbox as _chat_outbox
    _chat_outbox.install_request_pacing(_tg_helper)
except Exception:
    logging.exception("Could not install Telegram request pacing — continuing without it")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# Auto-track real users on any group interaction so /buzz reaches lurkers
# who haven't voted yet. Wrapped in try/except because under tests the
# telebot module is a MagicMock — BaseMiddleware isn't a real class then,
# and the subclass declaration would fail at import time.
try:
    from telebot.asyncio_handler_backends import BaseMiddleware

    class _MemberTrackingMiddleware(BaseMiddleware):
        def __init__(self):
            super().__init__()
            self.update_types = ['message', 'callback_query']

        async def pre_process(self, message, data):
            # First, before any early return below. The question this answers
            # is "did an update reach us at all", which is true even for the
            # DMs and bot-authored updates that member tracking skips.
            note_update("callback_query" if getattr(message, "message", None) is not None
                        else "message")
            try:
                # CallbackQuery: chat lives on .message.chat; plain Message: on .chat
                msg_obj = getattr(message, 'message', None)
                chat = msg_obj.chat if msg_obj is not None else getattr(message, 'chat', None)
                user = getattr(message, 'from_user', None)
                if chat is None or user is None or getattr(user, 'is_bot', False):
                    return
                # chat_members is a per-group roster; DMs (chat.id > 0) are excluded.
                if getattr(chat, 'id', 0) >= 0:
                    return
                uid = getattr(user, 'id', None)
                if not isinstance(uid, int):
                    return
                from db import upsert_chat_member, update_chat_group_name
                first_name = (getattr(user, 'first_name', None) or '').strip() or str(uid)
                upsert_chat_member(chat.id, uid, first_name, user.username or None)
                title = getattr(chat, 'title', None)
                if title:
                    update_chat_group_name(chat.id, title)
            except Exception:
                logging.exception("member tracking middleware: ignored failure")

        async def post_process(self, message, data, exception):
            pass

    bot.setup_middleware(_MemberTrackingMiddleware())
except Exception:
    logging.debug("Member-tracking middleware not installed (likely test environment)")


def data_file_path(filename: str) -> str:
    return os.path.join(BASE_DIR, filename)


# ── In-memory state ───────────────────────────────────────────────────────────

# (chat_id, rollcall_db_id) -> set of user_ids selected as ghosts
_ghost_selections: dict = {}

# (chat_id, rollcall_db_id) keys whose ghost keyboard has the late-drop-out
# section expanded. Pure display state — selections themselves live in
# _ghost_selections and are persisted, this is not.
_ghost_show_out: set = set()

# (chat_id, user_id) -> {'rc_number': int, 'comment': str, '_ts': float} for pending reconfirmation.
# _ts is required so the memory_prune_loop drops abandoned entries via _prune_pending.
_pending_reconf: dict = {}

# /schedules multi-select state: chat_id -> set of template names currently checked
_sched_selection: dict = {}

# Rate limiting: (chat_id, user_id) -> last action timestamp
_rate_limits: dict = {}
_RATE_LIMIT_SECONDS = 2

# Pending delete confirmations: (chat_id, admin_user_id) -> {'name': str, 'rc_number': int, '_ts': float}
_pending_deletes: dict = {}

# Pending status overrides: (chat_id, admin_user_id) -> {'user': User, 'new_status': str, 'rc_number': int, '_ts': float}
_pending_overrides: dict = {}

# Pending /sif post-ghost-warning add: (chat_id, admin_user_id, proxy_name) -> {'comment': str, '_ts': float}
_pending_proxy_add: dict = {}

# Pending custom subsidy amount for /settle_dues's confirm card — consumed
# by the next free-text reply (a bare integer) rather than a callback tap.
# (chat_id, admin_user_id) -> {'rollcall_id': int, 'title': str, '_ts': float}
_pending_subsidy_input: dict = {}

# Pending partial-payment amount for the /mark_paid panel — same free-text
# reply mechanism as _pending_subsidy_input, kept separate since the two
# features are unrelated beyond sharing that mechanism.
# (chat_id, admin_user_id) -> {'member_name': str, '_ts': float}
_pending_payment_input: dict = {}

# Pending cancel-rollcall reason, after the panel's "Yes, cancel" confirm —
# the next free-text reply from this admin (or the Skip button) supplies the
# optional /xrc-style reason. Keyed by rc_db_id, not rc_number: renumbering
# from another admin's action while this one is still typing must not cancel
# the wrong rollcall.
# (chat_id, admin_user_id) -> {'rc_db_id': int, 'title': str, 'message_id': int, '_ts': float}
_pending_cancel_reason: dict = {}

# How long pending confirmations stay valid before being garbage-collected (seconds).
_PENDING_TTL_SECONDS = 3600


def _prune_pending(d: dict) -> None:
    """Drop entries older than _PENDING_TTL_SECONDS from a pending-action dict."""
    now = datetime.now().timestamp()
    stale = [k for k, v in d.items() if (now - (v.get('_ts', now))) > _PENDING_TTL_SECONDS]
    for k in stale:
        d.pop(k, None)


def _pending_live(d: dict, key) -> bool:
    """True if `key` is armed in a pending-reply dict and not yet expired.

    Message filters for "reply with ..." prompts must use this rather than a
    bare `key in d`: the prune loop only sweeps every 10 minutes (and some
    dicts are only pruned when a new prompt is armed), so an abandoned prompt
    would otherwise keep capturing that person's ordinary chat messages."""
    entry = d.get(key)
    if entry is None:
        return False
    if datetime.now().timestamp() - entry.get('_ts', 0) > _PENDING_TTL_SECONDS:
        d.pop(key, None)
        return False
    return True


# ── Centralized handler error wrapping ───────────────────────────────────────
# Exceptions whose `str(e)` is a curated user-facing message; the wrapper
# sends them verbatim. Anything else is logged with full traceback and the
# user gets a generic message (no internal details leaked).
from functools import wraps as _wraps  # noqa: E402

_GENERIC_ERROR_MSG = "⚠️ Something went wrong. The error has been logged."


def _handler_chat_id(arg):
    """Pull a chat_id out of a Message or CallbackQuery."""
    try:
        if getattr(arg, 'chat', None) is not None:
            return arg.chat.id
        if getattr(arg, 'message', None) is not None:
            return arg.message.chat.id
    except Exception:
        return None
    return None


async def best_effort(awaitable, what: str, cid: int) -> bool:
    """Await a Telegram call made AFTER a change (vote, close, cancel) was
    saved; never raise.

    The saved change is the state. If a message about it can't be delivered — a
    deleted panel, a network blip, a rate limit that outlasted the pacing in
    chat_outbox — that is logged, the next step (promotion notice, panel
    refresh) still runs, and the voter is never told "something went wrong"
    about a vote that worked. Returns True if it went out.
    """
    try:
        await awaitable
        return True
    except Exception as e:
        logging.warning("Change saved; %s not delivered (chat=%s): %s", what, cid, e)
        return False


def guarded(handler):
    """For a message handler with no try/except of its own: any exception
    becomes reply_error (a curated message, or a safe generic one with the
    traceback logged) instead of the command going silent."""
    @_wraps(handler)
    async def run(message):
        try:
            return await handler(message)
        except Exception as e:
            await reply_error(message, e)
    return run


async def reply_error(target, e):
    """Reply with an error message that's safe to expose to users.

    `target` may be a chat_id (int), a Message, or a CallbackQuery.

    User-facing exception classes (defined in exceptions.py) are sent verbatim
    because their message is curated. Anything else is logged with a full
    traceback and the user sees a generic "something went wrong" message — no
    Python internals (Markdown parse errors, KeyError text, DB error strings)
    leak into the chat."""
    cid = target if isinstance(target, int) else _handler_chat_id(target)
    if cid is None:
        return
    if getattr(e, "error_code", None) == 429:
        # Telegram throttled a reply after the command had already done its
        # work (every change is saved before it's announced). Telling the
        # user "something went wrong" would be false — and would itself be
        # refused. Pacing already waited up to chat_outbox.MAX_WAIT.
        logging.warning("Reply not delivered — Telegram rate limit (chat=%s): %s", cid, e)
        return
    if isinstance(e, _USER_FACING_EXCEPTIONS):
        msg = str(e)
    else:
        logging.exception(f"Non-user-facing exception caught in handler: {type(e).__name__}: {e}")
        _record_error(e)
        msg = _GENERIC_ERROR_MSG
    try:
        await bot.send_message(cid, msg)
    except Exception:
        logging.exception("reply_error: failed to send error reply")

# Per-chat /buzz rate limiting: chat_id -> last buzz timestamp
_buzz_cooldowns: dict = {}
_BUZZ_COOLDOWN_SECONDS = 30

# Cooldown for recurring background-loop warnings (e.g. the scheduler
# repeatedly hitting "max 3 active rollcalls" on a template that fires
# daily): (chat_id, condition_key) -> last-announced timestamp. Keeps a
# genuinely-persistent condition from flooding the group with the same
# message every time a periodic check re-evaluates it — see
# _should_notify_group.
_group_warning_cooldowns: dict = {}
_GROUP_WARNING_COOLDOWN_SECONDS = 24 * 60 * 60

# Panel message tracking: (chat_id, rc_1based) -> message_id of the active panel message
_panel_msg_ids: dict = {}

# Audit log display settings
_AUDIT_PER_PAGE = 15


# ── Timestamp helper ──────────────────────────────────────────────────────────

def _ts() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


# ── Graceful edit helpers ─────────────────────────────────────────────────────

def markup_sig(kb) -> str:
    """What a keyboard shows, comparable: button texts, callbacks and links
    (live_sync redraws a message only when this or its text changed)."""
    rows = getattr(kb, "keyboard", None) or []
    out = []
    for row in rows:
        for b in (row if isinstance(row, (list, tuple)) else [row]):
            out.append((getattr(b, "text", ""), getattr(b, "callback_data", None), getattr(b, "url", None)))
    return repr(out)


async def safe_edit_text(cid: int, msg_id: int, text: str, reply_markup=None, parse_mode: str = None) -> bool:
    """Edit a message text; swallow failures gracefully (log WARNING, return False).

    Returns True if the edit succeeded, False otherwise. Callers that need a
    fallback send_message can branch on the return value.
    """
    try:
        await bot.edit_message_text(text, cid, msg_id, reply_markup=reply_markup, parse_mode=parse_mode)
        return True
    except Exception as e:
        if "message is not modified" in str(e).lower():
            return True
        logging.warning("edit_message_text failed (chat=%s msg=%s): %s", cid, msg_id, e)
        return False


async def safe_edit_markup(cid: int, msg_id: int, reply_markup=None) -> bool:
    """Edit reply markup only; swallow failures gracefully."""
    try:
        await bot.edit_message_reply_markup(cid, msg_id, reply_markup=reply_markup)
        return True
    except Exception as e:
        if "message is not modified" in str(e).lower():
            return True
        logging.warning("edit_message_reply_markup failed (chat=%s msg=%s): %s", cid, msg_id, e)
        return False


async def send_long(cid: int, text: str, **kwargs):
    """bot.send_message for text that can outgrow Telegram's 4096-character
    limit (help lists, anything rendered from a growing list). Telegram
    refuses an over-long message outright, so it is split at blank lines /
    line breaks and sent in order; reply_markup rides on the last piece, so
    buttons stay under the text they belong to. Returns the last Message."""
    pieces = split_for_telegram(text)
    markup = kwargs.pop("reply_markup", None)
    sent = None
    for i, piece in enumerate(pieces):
        extra = {"reply_markup": markup} if markup is not None and i == len(pieces) - 1 else {}
        sent = await bot.send_message(cid, piece, **kwargs, **extra)
    return sent


async def send_md_fallback(cid: int, text: str, **kwargs):
    """Send with Markdown, retrying as plain text if Telegram rejects parsing.

    User-controlled strings (names, titles) interpolated into Markdown can
    contain unmatched */_/` entities, which makes Telegram reject the whole
    message with a 400. For ledger announcements that message IS the
    durability layer — losing it is data loss. Degrading to plain text keeps
    the record in the chat history.

    Also retries once on transient network/timeout errors (getUpdates and
    send_message share the bot's aiohttp session, so a connectivity blip can
    make an otherwise-successful DB write's confirmation vanish silently —
    seen in production as a "no ack" report even though the write logged
    fine). A final failure is always logged loudly rather than swallowed.

    Text past Telegram's length limit goes out in several messages (see
    send_long) — retrying a too-long message can only fail again.
    """
    pieces = split_for_telegram(text)
    if len(pieces) > 1:
        markup = kwargs.pop("reply_markup", None)
        sent = None
        for i, piece in enumerate(pieces):
            extra = {"reply_markup": markup} if markup is not None and i == len(pieces) - 1 else {}
            sent = await send_md_fallback(cid, piece, **kwargs, **extra)
        return sent
    try:
        return await bot.send_message(cid, text, parse_mode="Markdown", **kwargs)
    except Exception as e:
        if "can't parse entities" in str(e).lower():
            logging.warning("Markdown parse failed for chat %s; resending plain", cid)
            try:
                return await bot.send_message(cid, text, **kwargs)
            except Exception:
                logging.exception("send_md_fallback: plain-text resend failed for chat %s", cid)
                raise
        logging.warning("send_md_fallback: send failed for chat %s (%s), retrying once", cid, e)
        try:
            await asyncio.sleep(0.5)
            return await bot.send_message(cid, text, parse_mode="Markdown", **kwargs)
        except Exception:
            logging.exception("send_md_fallback: retry failed for chat %s — message lost: %r", cid, text[:200])
            raise


# ── Task helpers ──────────────────────────────────────────────────────────────

# Last unhandled-error signal for /health diagnostics
_last_error_state = {'at': None, 'msg': None}

# Telegram connectivity status — set in runner.py after startup get_me() check.
# ok=None means the check has not run yet (REST API started before bot init).
_telegram_status: dict = {"ok": None, "checked_at": None, "bot_username": None}



# ── Inbound-update liveness ───────────────────────────────────────────────────
#
# Is the bot actually RECEIVING anything? Every other health signal answers
# "is this subsystem alive": database, Telegram reachability, scheduler, prune,
# backups, uptime. None of them answer the one question the bot exists for.
#
# Sept 2026: Telegram's stored allowed_updates lost callback_query, so button
# presses were never delivered. Typed commands worked. /health was green, the
# Docker healthcheck was green, the watchdog stayed quiet, and the container
# reported (healthy) for three days — because get_me() succeeds perfectly well
# on a bot that cannot hear anything. The same week, a stray webhook produced
# an identical silence from an entirely different cause.
#
# Tracked PER UPDATE TYPE on purpose. One combined timestamp says "something
# arrived recently" and would have looked fine throughout that outage, since
# messages never stopped. Per type says:
#
#     message 2m ago · callback_query 3d ago
#
# which names the fault outright instead of merely hinting that one exists.
_last_update_state: dict = {}

# Persisted at most this often. The in-memory value updates on every single
# update; the database write is throttled because this is a hot path.
_UPDATE_PERSIST_EVERY = 60
_last_update_persist: dict = {"at": 0.0}

_UPDATE_KEY = "last_update_received"


def note_update(kind: str) -> None:
    """Record that an update of `kind` just arrived. Called per update.

    Best-effort throughout: a liveness stamp must never be the reason an
    actual update fails to be handled.
    """
    try:
        from services import traffic
        traffic.count("telegram")
    except Exception:
        pass
    try:
        now = time.time()
        _last_update_state[kind] = now
        if now - _last_update_persist["at"] < _UPDATE_PERSIST_EVERY:
            return
        _last_update_persist["at"] = now
        # Persisted so the signal survives a restart. Without this, a bot
        # restarting daily would reset the clock every morning and three days
        # of deafness would never look older than a few hours.
        import json as _json
        from db import set_system_config
        set_system_config(_UPDATE_KEY, _json.dumps(
            {k: int(v) for k, v in _last_update_state.items()}))
    except Exception:
        logging.debug("note_update: could not record inbound update", exc_info=True)


def load_update_state() -> None:
    """Restore the last-seen stamps from a previous run. Called once at boot."""
    try:
        import json as _json
        from db import get_system_config
        raw = get_system_config(_UPDATE_KEY)
        if not raw:
            return
        for k, v in (_json.loads(raw) or {}).items():
            # A live stamp from this process always wins over a stored one.
            if k not in _last_update_state:
                _last_update_state[k] = float(v)
    except Exception:
        logging.warning("Could not restore inbound-update stamps", exc_info=True)


def update_ages() -> dict:
    """{update_type: seconds since one last arrived}, most recent first."""
    now = time.time()
    return {k: max(0.0, now - v)
            for k, v in sorted(_last_update_state.items(), key=lambda kv: -kv[1])}


def seconds_since_any_update():
    """Age of the most recent update of ANY type, or None if we've never seen one."""
    ages = update_ages()
    return min(ages.values()) if ages else None


# ── Delivery configuration check ──────────────────────────────────────────────
#
# The per-type ages above DIAGNOSE a silence but cannot safely ALARM on one:
# a group that simply never taps buttons would look identical to this outage,
# so alerting on a stale type would cry wolf and get muted.
#
# This checks the cause directly instead. Telegram stores allowed_updates
# server-side, and runner.allowed_updates() asserts our list on every poll —
# so if what Telegram has stored is missing something we asked for, that is
# unambiguous and needs no heuristic. It is the exact condition that made
# every button dead in Sept 2026, catchable before anyone presses one.
#
# Checked on a slow cadence from the minute tick, never at startup: polling has
# to have run at least once for our list to have been asserted, so a boot-time
# check would read the previous value and cry wolf on every deploy.
_delivery_state: dict = {"checked_at": None, "missing": [], "ok": None}
_DELIVERY_CHECK_EVERY = 3600
_last_delivery_check: dict = {"at": 0.0}


async def check_update_delivery(force: bool = False) -> dict:
    """Ask Telegram which update types it will actually deliver to us."""
    now = time.time()
    if not force and now - _last_delivery_check["at"] < _DELIVERY_CHECK_EVERY:
        return _delivery_state
    _last_delivery_check["at"] = now
    try:
        from runner import allowed_updates
        info = await bot.get_webhook_info()
        stored = set(getattr(info, "allowed_updates", None) or [])
        # An empty list is Telegram's "everything except chat_member" default,
        # which delivers all of ours — not a fault.
        missing = sorted(set(allowed_updates()) - stored) if stored else []
        _delivery_state.update(
            checked_at=datetime.now().isoformat(timespec="seconds"),
            missing=missing, ok=not missing,
        )
        if missing:
            logging.error(
                "🔴 Telegram will NOT deliver %s — those updates never reach this "
                "bot, so anything relying on them is silently dead. Restarting "
                "re-asserts the list.", ", ".join(missing),
            )
    except Exception:
        # Unknown, not broken: never turn an API hiccup into a false alarm.
        logging.warning("Could not check update delivery config", exc_info=True)
        _delivery_state.update(ok=None)
    return _delivery_state

def _record_error(exc: BaseException) -> None:
    """Record the last unhandled error so /health can surface it."""
    try:
        _last_error_state['at'] = datetime.now().isoformat(timespec='seconds')
        _last_error_state['msg'] = f"{type(exc).__name__}: {str(exc)[:80]}"
    except Exception:
        pass


def _log_task_exc(task: asyncio.Task) -> None:
    """Done-callback for fire-and-forget tasks — logs any unhandled exception."""
    if not task.cancelled() and task.exception():
        exc = task.exception()
        logging.error(f"Background task '{task.get_name()}' raised: {exc}")
        _record_error(exc)


# ── Rate-limit helpers ────────────────────────────────────────────────────────

def _is_rate_limited(chat_id: int, user_id: int) -> bool:
    """Return True if this user has acted within the rate limit window."""
    key = (chat_id, user_id)
    now = datetime.now().timestamp()
    last = _rate_limits.get(key, 0)
    if now - last < _RATE_LIMIT_SECONDS:
        return True
    _rate_limits[key] = now
    return False


def _is_buzz_rate_limited(chat_id: int) -> bool:
    """Return True if /buzz was used in this chat within the cooldown window."""
    now = datetime.now().timestamp()
    last = _buzz_cooldowns.get(chat_id, 0)
    if now - last < _BUZZ_COOLDOWN_SECONDS:
        return True
    _buzz_cooldowns[chat_id] = now
    return False


def _should_notify_group(chat_id: int, condition_key: str) -> bool:
    """Check whether a background-loop warning is due to be (re-)posted to
    the group: True on first occurrence of this exact (chat, condition)
    pair, or once the cooldown window has elapsed since it was last
    announced — False otherwise.

    This only *checks* the cooldown — it does not stamp it. Callers must
    call `_mark_group_notified(chat_id, condition_key)` themselves, and only
    after the send has actually succeeded. (Stamping unconditionally here,
    before the caller even attempts the send, meant a failed send — a
    network blip, a momentary Telegram outage — silently "used up" the
    cooldown window with nothing having been delivered.)

    For a condition that resolves itself instantly (a one-off blip) this
    never matters. It exists for conditions a periodic scheduler re-checks
    on every tick and that only a human can actually resolve (e.g. "3
    rollcalls already open" — clears when an admin runs /erc) — without
    this gate, a daily-recurring template stuck on that condition posts the
    identical warning to the group every single day forever.

    Callers should always `logging.warning(...)` unconditionally regardless
    of this return value, so every occurrence is still visible in the logs
    even while the group-facing message is suppressed."""
    key = (chat_id, condition_key)
    now = datetime.now().timestamp()
    last = _group_warning_cooldowns.get(key, 0)
    return now - last >= _GROUP_WARNING_COOLDOWN_SECONDS


def _mark_group_notified(chat_id: int, condition_key: str) -> None:
    """Record that the group was just successfully notified for (chat,
    condition) — call this only after the send succeeds, right after a
    `_should_notify_group` check returned True."""
    _group_warning_cooldowns[(chat_id, condition_key)] = datetime.now().timestamp()


# ── User / mention helpers ────────────────────────────────────────────────────

def _get_display_name(tg_user) -> str:
    """Return a safe, non-None display name for a Telegram user object."""
    return tg_user.first_name or tg_user.last_name or str(tg_user.id)


def _is_web_only(user_id) -> bool:
    from identity_space import is_local_user
    return is_local_user(user_id)


def format_mention(user: User) -> str:
    """Real users: @username or tg:// link. Proxy users: plain name."""
    if _is_web_only(user.user_id):
        # No Telegram account: a tg:// link would point at nobody.
        return user.name
    if isinstance(user.user_id, int):
        if user.username:
            return f"@{user.username}"
        return f"[{user.name}](tg://user?id={user.user_id})"
    return user.name


def format_mention_with_name(user: User) -> str:
    """@username (FirstName) or [FirstName](tg://...) for real users; plain name for proxies."""
    if _is_web_only(user.user_id):
        # No Telegram account: a tg:// link would point at nobody.
        return user.name
    if isinstance(user.user_id, int):
        if user.username:
            return f"@{user.username} ({user.name})"
        return f"[{user.name}](tg://user?id={user.user_id})"
    return user.name


# A "yes, admin" answer from Telegram, reused for a minute. An admin working
# through a panel (the late/no-show review, the penalty panel) taps a dozen
# times in a row, and asking Telegram before answering each tap made every
# one of them wait a round trip. Only a yes is kept: someone just made an
# admin is never refused for a minute, and a demotion reaches us within one
# (the web admin check reuses its membership answer for the same 60 s).
_ADMIN_TTL_SECONDS = 60
_admin_yes: dict = {}


def reset_admin_cache_for_tests() -> None:
    _admin_yes.clear()


async def is_chat_admin(cid: int, uid: int) -> bool:
    """True if the chat's admin-mode setting is off, or uid is a Telegram
    chat administrator/creator. Shared gate for admin-only inline callbacks
    in the chat they act on (settle_dues, penalty panel, payment panel,
    pick_collector, the late/no-show review) — each call site keeps its own
    alert message/return value on failure.

    Distinct from functions.py's admin_rights(message, manager), which
    takes a message object (used at command entry points, not callbacks)."""
    if not manager.get_admin_rights(cid):
        return True
    key = (cid, uid)
    now = time.monotonic()
    if _admin_yes.get(key, 0) > now:
        return True
    member = await bot.get_chat_member(cid, uid)
    ok = member.status in ("administrator", "creator")
    if ok:
        if len(_admin_yes) > 4096:
            _admin_yes.clear()
        _admin_yes[key] = now + _ADMIN_TTL_SECONDS
    else:
        _admin_yes.pop(key, None)
    return ok


async def can_administer_chat(cid: int, uid: int) -> bool:
    """is_chat_admin for a tap that did NOT come from inside the chat it
    acts on (a button in a DM that starts something in a group).

    A message posted in a group proves its sender is there; a DM button
    proves nothing about the group it names, and the "everyone is an admin
    until /set_admins" default would otherwise let anyone who knows a
    group's chat id act in it. So this always asks Telegram: the user must
    still be in the group, and an admin there if the group is locked down.
    Fails closed — if Telegram can't be asked, the answer is no.
    """
    try:
        member = await bot.get_chat_member(cid, uid)
    except Exception:
        logging.warning("can_administer_chat: get_chat_member failed chat=%s user=%s",
                        cid, uid, exc_info=True)
        return False
    status = getattr(member, "status", None)
    if manager.get_admin_rights(cid):
        return status in ("administrator", "creator")
    if status == "restricted":
        # A restricted user may have left; is_member says which.
        return getattr(member, "is_member", None) is True
    return status in ("member", "administrator", "creator")


def voter_name_md(user: User) -> str:
    """A person's own vote echoed to the group: their name, NO tag. They
    just tapped it — an @ would ping them on every vote. Tags are kept for
    news someone must hear (moved off the waiting list, their guest moved,
    a no-show warning, the late/no-show tag post)."""
    return _esc_md(user.name or user.first_name or "Someone")


def format_mention_with_name_md(user: User) -> str:
    """Markdown-safe version: escapes special chars in @username/name; preserves tg:// links."""
    if _is_web_only(user.user_id):
        # No Telegram account: a tg:// link would point at nobody.
        return _esc_md(user.name)
    if isinstance(user.user_id, int):
        if user.username:
            return f"@{_esc_md(user.username)} ({_esc_md(user.name)})"
        return f"[{_esc_md(user.name)}](tg://user?id={user.user_id})"
    return _esc_md(user.name)


async def warn_no_username(cid: int, first_name: str) -> None:
    """Warn in group that this user has no Telegram username set."""
    try:
        await bot.send_message(
            cid,
            f"⚠️ {first_name}, you don't have a Telegram username set.\n"
            "Please set one: Settings → Edit Profile → Username\n"
            "The bot uses it for logging and identification.",
        )
    except Exception as e:
        logging.warning(f"[warn_no_username] Could not send warning to chat {cid} for {first_name}: {e}")


async def _dm_promoted_real_user(user_id: int, rc_title: str, rc_number: int) -> None:
    """DM a real user that they've been promoted from waitlist to IN."""
    try:
        await bot.send_message(
            user_id,
            f"🎉 Good news! A spot opened up and you're now *IN* for *{_esc_md(rc_title)}* (ID: {rc_number}). See you there!",
            parse_mode="Markdown",
        )
    except Exception as e:
        logging.warning(
            f"[_dm_promoted_real_user] Could not DM user {user_id} for '{rc_title}' (#{rc_number}): {e} "
            f"— user may not have started the bot"
        )


# ── RollCall DB-id helper ─────────────────────────────────────────────────────

def get_rc_db_id(rc) -> Optional[int]:
    """Safely retrieve the DB primary key from a RollCall object (checks rc.id and rc.db_id)."""
    val = getattr(rc, "id", None) or getattr(rc, "db_id", None)
    if val is None:
        logging.warning(
            f"RollCall '{getattr(rc, 'title', '?')}' has no DB id — "
            "stats and proxy DB calls will be skipped for this rollcall."
        )
    return val


# ── Timestamp formatter (used by history/stats) ───────────────────────────────

def _fmt_ended_at(ended_at) -> str:
    if not ended_at:
        return "Unknown date"
    if isinstance(ended_at, str):
        try:
            ended_at = datetime.fromisoformat(ended_at.replace("Z", "+00:00"))
        except Exception:
            return str(ended_at)
    try:
        return ended_at.strftime("%d %b %Y")
    except Exception:
        return str(ended_at)


# ── Ghost keyboard builder ────────────────────────────────────────────────────

# Telegram's cap on buttons in one inline keyboard.
_GHOST_KB_MAX_BUTTONS = 100

def namesake_labels(users: list) -> dict:
    """{ident: label} for people listed together (ident = guest name, else
    user id — as the review keys them). A first name only one of them has is
    shown as is; two people with the same name (any capitals) are told
    apart: a member by "(username)" — no @: it is a label, never a tag (the
    one post that tags people is the late/no-show tag post); members with no username by "(1)",
    "(2)"… in list order (the only one without keeps the bare name); a
    guest sharing a member's name gets "(guest)"."""
    def first(u):
        return (u.get("proxy_name") if u.get("proxy_name") is not None
                else u.get("first_name") or u.get("username") or str(u.get("user_id")))
    count: dict = {}
    bare: dict = {}           # namesake members without a username
    for u in users:
        k = (first(u) or "").strip().casefold()
        count[k] = count.get(k, 0) + 1
        if u.get("proxy_name") is None and not u.get("username"):
            bare[k] = bare.get(k, 0) + 1
    seq: dict = {}
    out: dict = {}
    for u in users:
        name = first(u) or "?"
        k = name.strip().casefold()
        pname = u.get("proxy_name")
        ident = pname if pname is not None else u.get("user_id")
        if count[k] < 2:
            out[ident] = name
        elif pname is not None:
            out[ident] = f"{name} (guest)"
        elif u.get("username"):
            out[ident] = f"{name} ({u['username']})"
        else:
            seq[k] = seq.get(k, 0) + 1
            out[ident] = f"{name} ({seq[k]})" if bare[k] > 1 else name
    return out


def _ghost_row(rc_db_id: int, u: dict, selected_ids: set, suffix: str = "",
               late: set | None = None, compact: bool = False, label: str | None = None) -> list:
    """One player's row in the post-game review: their name (showing the
    mark, tapping it only explains), then 👻 no-show, then ⏰ late — only one
    of the two can be on. `late=None` (a late drop-out, who never came):
    no ⏰, only 👻. `compact` (a big game — see _GHOST_KB_MAX_BUTTONS): the
    name button IS the 👻 toggle, one button fewer per player."""
    from services.late_arrivals import who_key
    proxy_name = u.get('proxy_name')
    if proxy_name is not None:
        ident, name = proxy_name, proxy_name
        ghost_data = f"ghost_togp_{rc_db_id}_{callback_key(proxy_name)}"
    else:
        ident = u['user_id']
        name = u.get('first_name') or u.get('username') or str(ident)
        ghost_data = f"ghost_tog_{rc_db_id}_{ident}"
    if label:
        name = label
    is_ghost = ident in selected_ids
    is_late = late is not None and who_key(u.get('user_id'), proxy_name) in late
    if compact:
        label = ("👻 ✓ " if is_ghost else "👻 ") + ("⏰ " if is_late else "") + f"{name}{suffix}"
        row = [InlineKeyboardButton(label, callback_data=ghost_data)]
        if late is not None:
            row.append(_late_button(rc_db_id, u, late))
        return row
    mark = "👻 " if is_ghost else ("⏰ " if is_late else "")
    row = [InlineKeyboardButton(f"{mark}{name}{suffix}", callback_data=f"ghost_info_{rc_db_id}"),
           InlineKeyboardButton("👻 ✓" if is_ghost else "👻", callback_data=ghost_data)]
    if late is not None:
        row.append(_late_button(rc_db_id, u, late))
    return row


def _late_button(rc_db_id: int, u: dict, late: set) -> InlineKeyboardButton:
    """The ⏰ toggle beside a player in the post-game review."""
    from services.late_arrivals import who_key
    proxy_name = u.get('proxy_name')
    marked = who_key(u.get('user_id'), proxy_name) in late
    label = "⏰ ✓" if marked else "⏰"
    if proxy_name is not None:
        return InlineKeyboardButton(label, callback_data=f"ghost_latep_{rc_db_id}_{callback_key(proxy_name)}")
    return InlineKeyboardButton(label, callback_data=f"ghost_late_{rc_db_id}_{u['user_id']}")


def _build_ghost_select_keyboard(rc_db_id: int, in_users: list, selected_ids: set,
                                 out_users: list = None, show_out: bool = False) -> InlineKeyboardMarkup:
    """Build the ghost selection keyboard. Handles both real users and proxy users.

    `out_users` are members who ended the session in the OUT list. They are not
    shown by default — the normal question is "who said IN and didn't turn up"
    — but a late drop-out that left the side short is a no-show too, and there
    was previously no way to record one. The "＋ Someone who dropped out late"
    button reveals them; once revealed they toggle through exactly the same
    callbacks, so a selected OUT member survives a keyboard rebuild.
    """
    markup = InlineKeyboardMarkup(row_width=3)
    # Each IN player: [name] [👻 no-show] [⏰ late] (services/late_arrivals).
    # On time is the default; the two marks exclude each other.
    from services.late_arrivals import late_keys
    from services import ghost as _ghost_svc
    late = late_keys(rc_db_id)
    # Already a no-show for this game (charged the no-show penalty): ticked.
    selected_ids = set(selected_ids) | _ghost_svc.recorded(rc_db_id)
    out_users = out_users or []
    # Telegram refuses a keyboard of more than 100 buttons — the review
    # would never be posted (or never redraw). A big game gets the compact
    # rows, [👻 name] [⏰], which fit as many players as the review always did.
    shown_out = len(out_users) if show_out else 0
    full = 3 * len(in_users) + 2 * shown_out + (1 if out_users else 0) + 1
    compact = full > _GHOST_KB_MAX_BUTTONS
    # Two players with the same first name must be told apart here, or
    # nobody can tell which one to mark (namesake_labels).
    labels = namesake_labels(list(in_users) + list(out_users))

    def lab(u):
        return labels.get(u.get('proxy_name') if u.get('proxy_name') is not None else u.get('user_id'))
    for u in in_users:
        markup.row(*_ghost_row(rc_db_id, u, selected_ids, late=late, compact=compact, label=lab(u)))

    if out_users:
        if show_out:
            markup.add(InlineKeyboardButton(
                "— dropped out late —", callback_data=f"ghost_lessout_{rc_db_id}"))
            for u in out_users:
                markup.row(*_ghost_row(rc_db_id, u, selected_ids, suffix=" (was OUT)",
                                       compact=compact, label=lab(u)))
        else:
            n_sel = sum(
                1 for u in out_users
                if (u.get('proxy_name') or u.get('user_id')) in selected_ids
            )
            label = "＋ Someone who dropped out late"
            if n_sel:
                label += f" ({n_sel} 👻)"
            markup.add(InlineKeyboardButton(label, callback_data=f"ghost_moreout_{rc_db_id}"))

    markup.add(InlineKeyboardButton("✅ Done", callback_data=f"ghost_done_{rc_db_id}"))
    return markup
