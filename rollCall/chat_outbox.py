"""Outbound pacing for group chats: burst-safe delivery and panel coalescing.

Why this exists. Telegram limits how fast a bot may post in one group (about
one message a second, ~20 a minute). Every vote makes the bot post twice —
"X is now IN!" and a panel edit — so ten members whose scheduled /in all fire
at 9:01 ask for ~20 messages in one second, and Telegram answers most of
them with 429 "Too Many Requests: retry after N". Those messages were lost.

It applies to EVERY message the bot posts, whatever command, background job
or web action caused it: install_request_pacing() wraps telebot's single
request function, so the limit is respected at the one place all of them
pass through. (Telegram counts every message to a chat, not per command.)

Two mechanisms, both invisible in normal use:

1. ``deliver(cid, factory)`` — sends now. Only after Telegram has refused a
   send to this chat does it start pacing: later sends to that chat queue in
   FIFO order, wait until Telegram's ``retry_after`` has passed, then go out
   about one a second. A send gives up (GaveUp, logged by the caller) only
   when Telegram asks it to wait past ``MAX_WAIT`` from when it was made;
   time spent waiting its turn in the queue doesn't count against that, so
   in a long rush a message can still go out after more than MAX_WAIT —
   late beats lost. No 429 → no waiting, no lock: the exact call that was
   made before this module existed.

2. ``coalesce(key, leading, trailing)`` — the panel. The first refresh runs
   immediately, exactly as before. Refreshes requested WHILE one is in flight
   don't each redraw: they mark the panel dirty, and one trailing redraw runs
   after the burst settles, reading the state as it is then. If anything
   changes during that redraw it runs again, so the final panel always shows
   everyone. A lone refresh never waits.

Neither touches votes. A vote and its position are saved under the chat write
lock before any of this runs; this module only decides when Telegram hears
about it.

Not persisted: a trailing redraw pending at shutdown is lost, leaving the
panel stale until the next change. Votes are unaffected (they're in the DB).
"""
import asyncio
import logging
import re
import time

# Injectable so tests can run a burst on a fake clock instead of real seconds.
_clock = time.monotonic
_sleep = asyncio.sleep

MAX_WAIT = 60.0          # give up if Telegram asks a send to wait past this (see deliver)
RECOVERY_SPACING = 1.0   # pace while recovering from a 429 (Telegram: ~1/s/chat)
PANEL_SETTLE = 1.0       # how long a burst gets to settle before the final redraw
PANEL_RETRIES = 1        # a failed panel draw is retried this many times
_DEFAULT_RETRY_AFTER = 3.0

_blocked_until: dict = {}   # chat_id -> monotonic time Telegram said to wait until
_chat_locks: dict = {}      # chat_id -> asyncio.Lock queueing sends during recovery
_queued: dict = {}          # chat_id -> sends currently waiting in recovery
_inflight: dict = {}        # coalesce key -> {"dirty": bool}
_trailing_tasks: set = set()


def is_rate_limited(e) -> bool:
    # Duck-typed: unit tests replace telebot with mocks, so isinstance on
    # ApiTelegramException is not available everywhere this runs.
    return getattr(e, "error_code", None) == 429


def retry_after(e) -> float:
    """Seconds Telegram asked us to wait; at least 1, so a malformed or zero
    value can't turn the retry loop into a spin."""
    params = (getattr(e, "result_json", None) or {}).get("parameters") or {}
    try:
        return max(1.0, float(params.get("retry_after", _DEFAULT_RETRY_AFTER)))
    except (TypeError, ValueError):
        return _DEFAULT_RETRY_AFTER


class GaveUp(Exception):
    """A send could not go out within MAX_WAIT. error_code 429 so callers
    handle it exactly like Telegram's own refusal."""
    error_code = 429


def _recovering(cid) -> bool:
    return _blocked_until.get(cid, 0.0) > _clock() or _queued.get(cid, 0) > 0


def _note_refused(cid, e) -> None:
    until = _clock() + retry_after(e)
    if until > _blocked_until.get(cid, 0.0):
        _blocked_until[cid] = until


async def deliver(cid, factory, max_wait: float = MAX_WAIT, retry: bool = True):
    """Await ``factory()`` — a zero-arg callable that makes ONE fresh Telegram
    call — for chat ``cid``, waiting out Telegram's rate limit if needed.

    Returns the call's result. Non-429 errors propagate unchanged on the
    first occurrence. Raises GaveUp (error_code 429) — and the caller logs it
    — when Telegram's retry_after would push the send past ``max_wait`` from
    when it was made. Waiting for its turn behind earlier queued sends is
    not cut short: the queue drains in order.

    The factory is only re-invoked after a 429, i.e. after Telegram said it
    did NOT post the message — so a retry can't duplicate one. retry=False
    (file uploads, whose stream the first attempt consumed) still waits its
    turn in the queue but makes a single attempt.
    """
    deadline = _clock() + max_wait
    if not _recovering(cid):
        # Normal path — the same single call as before this module existed.
        try:
            return await factory()
        except Exception as e:
            if not is_rate_limited(e):
                raise
            _note_refused(cid, e)
            if not retry:
                raise

    # Recovery: queue in arrival order behind earlier sends to this chat.
    _queued[cid] = _queued.get(cid, 0) + 1
    lock = _chat_locks.setdefault(cid, asyncio.Lock())
    try:
        async with lock:
            while True:
                wait = _blocked_until.get(cid, 0.0) - _clock()
                if wait > 0:
                    if _clock() + wait > deadline:
                        raise GaveUp(f"chat {cid}: Telegram rate limit outlasted {max_wait:.0f}s")
                    await _sleep(wait)
                try:
                    result = await factory()
                except Exception as e:
                    if not is_rate_limited(e):
                        raise
                    _note_refused(cid, e)
                    if not retry:
                        raise
                    continue
                # Posted. Space the next queued send ~1s behind this one.
                _blocked_until[cid] = max(_blocked_until.get(cid, 0.0),
                                          _clock() + RECOVERY_SPACING)
                return result
    finally:
        _queued[cid] -= 1
        if _queued[cid] <= 0:
            # Last one out: recovery over. Drop the chat from every table so
            # they only ever hold chats being throttled right now.
            _queued.pop(cid, None)
            _chat_locks.pop(cid, None)
            _blocked_until.pop(cid, None)


# Telegram methods that post into a chat, i.e. count toward its flood limit.
# Reads (getChatMember…) and answerCallbackQuery (no chat_id) are untouched.
PACED_METHODS = frozenset({
    "sendMessage", "editMessageText", "editMessageReplyMarkup", "editMessageCaption",
    "editMessageMedia", "sendPhoto", "sendDocument", "sendAnimation", "sendVideo",
    "sendAudio", "sendVoice", "sendSticker", "sendMediaGroup", "sendLocation",
    "sendPoll", "sendDice", "sendContact", "sendVenue", "copyMessage",
    "forwardMessage", "pinChatMessage", "unpinChatMessage", "unpinAllChatMessages",
    "deleteMessage",
})

# Telegram's "got the tap" (it stops the button's spinner). Every button calls
# it, most before doing their work.
TAP_ANSWER = "answerCallbackQuery"
TAP_ANSWER_WAIT = 5.0       # seconds; the pop-up is worth no more than that


async def answer_tap(send) -> bool:
    """Answer a tap without ever failing the button. On a slow connection the
    answer timed out, telebot tried again, Telegram said the tap was too old,
    and the button stopped there: nothing opened, or "Something went wrong"
    after a payment had been saved (owner, 2026-12-29)."""
    try:
        return await asyncio.wait_for(send(), TAP_ANSWER_WAIT)
    except Exception as e:
        why = str(e).lower()
        late = isinstance(e, asyncio.TimeoutError) or type(e).__name__ == "RequestTimeout" \
            or "query is too old" in why or "query id is invalid" in why
        # Anything else (a pop-up over 200 letters) is a mistake of ours.
        logging.log(logging.WARNING if late else logging.ERROR,
                    "Tap not answered, the button still works: %s: %s", type(e).__name__, e)
        return False


_orig_process_request = None    # telebot's real request function (tests swap in a fake)


# Parameters that name a chat or a person in a Bot API call.
_ID_PARAMS = ("chat_id", "user_id", "from_chat_id")


def refuse_local_ids(helper, url, params) -> None:
    """Never send a web-only group or person (identity_space) to Telegram.

    Raised as Telegram's own "chat not found", so every caller handles it the
    way it already handles a member who never started the bot or a group that
    removed it: best-effort sends log and move on, the state change stands.
    One check here covers every send, edit, DM and lookup, present and future
    — the same reason pacing lives here."""
    from identity_space import is_local_id
    for key in _ID_PARAMS:
        if is_local_id((params or {}).get(key)):
            e = helper.ApiTelegramException(url, None, {
                "error_code": 400,
                "description": f"Bad Request: chat not found ({LOCAL_REFUSAL_MARKER})",
            })
            e._rc_local = True
            raise e


# ── Quiet logs for web-only ids ───────────────────────────────────────────────
# Every best-effort send logs a warning (often with a traceback) when Telegram
# refuses it — right for a real chat, pure noise for a web-only group, where
# EVERY send is refused by design: a scheduled rollcall, its reminders, its
# panel. Rather than teach each of those call sites about web-only groups,
# one filter on the log handlers drops records caused by refuse_local_ids.
# Only those: a real Telegram error still logs exactly as before.

LOCAL_REFUSAL_MARKER = "web-only group or member — not on Telegram"
suppressed_local_refusals = 0


class _WebOnlyRefusalFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        global suppressed_local_refusals
        exc = record.exc_info[1] if record.exc_info else None
        hit = getattr(exc, "_rc_local", False) is True
        if not hit:
            try:
                hit = LOCAL_REFUSAL_MARKER in record.getMessage()
            except Exception:
                hit = False
        if hit:
            suppressed_local_refusals += 1
            return False
        return True


_FILTER = _WebOnlyRefusalFilter()


def install_log_filter() -> None:
    """Attach the filter to every root handler (idempotent). Handler-level,
    not logger-level: records logged on child loggers propagate to the root
    HANDLERS without passing the root logger's own filters."""
    for handler in logging.getLogger().handlers:
        if _FILTER not in handler.filters:
            handler.addFilter(_FILTER)


# Telegram makes a message as wide as its longest line, and its buttons with
# it: a tap that swaps a list for "Select list:" shrank everything and moved
# every button (owner, 2026-12-27). Text above buttons is brought to one width
# with blanks Telegram doesn't trim, here so no screen can forget it.
STEADY_WIDTH = 32          # about a phone's full message width
_BLANK = "\u2800"
_MARKUP = re.compile(r"</?[a-zA-Z][^>]*>|\]\([^)]*\)|(?<!\\)[*_`\[]|\\(?=[*_`\[])")


def _line_width(line: str) -> int:
    """Letters as shown: no formatting, an emoji as two."""
    return sum(2 if ord(c) > 0x2BFF else 0 if c in "\ufe0f\u200d" else 1 for c in _MARKUP.sub("", line))


def shown_markdown(params):
    """The request's params, its Markdown as Telegram must get it
    (utils.text.shown_markdown): here, so no message can forget it."""
    if str((params or {}).get("parse_mode") or "").lower() != "markdown":
        return params
    from utils.text import shown_markdown as fix
    return {**params, **{k: fix(params[k]) for k in ("text", "caption") if isinstance(params.get(k), str)}}


def steady_width(params):
    """The request's params, its text widened when it has inline buttons."""
    text = (params or {}).get("text")
    if not isinstance(text, str) or '"callback_data"' not in str(params.get("reply_markup") or ""):
        return params
    lines = text.split("\n")
    if "```" in text or "<pre" in text or len(text) > 4000 or max(map(_line_width, lines)) >= STEADY_WIDTH:
        return params
    lines[0] += _BLANK * (STEADY_WIDTH - _line_width(lines[0]))
    return {**params, "text": "\n".join(lines)}


def install_request_pacing(helper) -> bool:
    """Route every chat-posting Telegram call through deliver().

    ``helper`` is ``telebot.asyncio_helper``; every API method calls its
    module-level ``_process_request``, so wrapping that one function covers
    every command, background job and web action — present and future.
    Idempotent. Returns False (and changes nothing) when telebot is mocked,
    as in the unit tests.
    """
    global _orig_process_request
    current = getattr(helper, "_process_request", None)
    if getattr(current, "_rc_paced", False) is True:   # `is`: a mock's attribute is truthy
        return True
    if not asyncio.iscoroutinefunction(current):
        return False
    _orig_process_request = current

    async def _paced(token, url, method='get', params=None, files=None, **kwargs):
        refuse_local_ids(helper, url, params)
        params = shown_markdown(params)
        if url in ("sendMessage", "editMessageText"):
            params = steady_width(params)
        elif url == TAP_ANSWER:
            return await answer_tap(lambda: _orig_process_request(token, url, method, params, files, **kwargs))
        chat = (params or {}).get("chat_id") if url in PACED_METHODS else None
        if chat is None:
            return await _orig_process_request(token, url, method, params, files, **kwargs)
        return await deliver(
            str(chat),
            lambda: _orig_process_request(token, url, method, params, files, **kwargs),
            retry=not files,
        )

    _paced._rc_paced = True
    helper._process_request = _paced
    return True


async def coalesce(key, leading, trailing) -> None:
    """Run ``leading()`` now unless a refresh for ``key`` is already in
    flight; in that case mark it dirty and return at once. A dirty key gets
    one ``trailing()`` redraw after PANEL_SETTLE, repeated until nothing
    changed during the last redraw.

    ``leading`` and ``trailing`` are zero-arg async callables. ``trailing``
    must read the CURRENT state (it runs later than the request).
    Exceptions from ``leading`` propagate to the caller, as before.

    A failed draw is retried ONCE, after PANEL_SETTLE: if ``leading`` raised,
    a trailing redraw is scheduled anyway; if a trailing redraw raises, it
    runs one more time. The allowance resets after every successful draw, so
    a failure late in a long rush gets its retry even if an earlier one used
    it. Without this a rush ended with a single redraw, and if that one
    failed the panel stayed stale until the next change. Two failures in a
    row stop it: a chat the bot can't post in must not spin forever.
    """
    state = _inflight.get(key)
    if state is not None:
        state["dirty"] = True
        return
    state = _inflight[key] = {"dirty": False, "retries": PANEL_RETRIES}
    try:
        await leading()
    except Exception:
        state["dirty"] = True               # draw again once things settle
        state["retries"] -= 1
        raise
    finally:
        if state["dirty"]:
            task = asyncio.create_task(_trail(key, state, trailing))
            task.add_done_callback(_log_task_exc)
            _trailing_tasks.add(task)
            task.add_done_callback(_trailing_tasks.discard)
        else:
            _inflight.pop(key, None)


async def _trail(key, state, trailing) -> None:
    try:
        while True:
            await _sleep(PANEL_SETTLE)
            state["dirty"] = False          # anything after this is drawn next round
            try:
                await trailing()
                state["retries"] = PANEL_RETRIES     # a success earns the next failure its retry
            except Exception:
                if state["retries"] > 0:
                    state["retries"] -= 1
                    state["dirty"] = True   # one more attempt after settling
                    logging.warning("Panel refresh failed (%s) — retrying once", key, exc_info=True)
                else:
                    logging.warning("Panel refresh failed (%s) — giving up until the next change",
                                    key, exc_info=True)
            if not state["dirty"]:
                return
    finally:
        _inflight.pop(key, None)


_debounced: dict = {}   # key → "changed again since this run read the state"


def debounce(key, fn, delay: float) -> None:
    """Run ``fn()`` once, ``delay`` seconds after the first call for ``key``;
    calls for the same key until then fold into that one run. ``fn`` is a
    zero-arg async callable that must read the CURRENT state. For redraws
    too costly to repeat on every change (a re-uploaded picture): a burst
    of changes costs one. The key stays held until ``fn`` has finished, so
    two runs never overlap (an older one finishing last would leave stale
    content); a call while it runs marks it dirty and it runs once more
    after another ``delay`` — the last change is never missed.
    ``drain()`` waits for it."""
    if key in _debounced:
        _debounced[key] = True
        return
    _debounced[key] = False

    async def _run():
        try:
            while True:
                await _sleep(delay)
                _debounced[key] = False          # what fn reads now covers every call so far
                try:
                    await fn()
                except Exception:
                    logging.exception("debounced redraw failed (%s)", key)
                if not _debounced.get(key):
                    return
        finally:
            _debounced.pop(key, None)

    task = asyncio.create_task(_run())
    task.add_done_callback(_log_task_exc)
    _trailing_tasks.add(task)
    task.add_done_callback(_trailing_tasks.discard)


def _log_task_exc(task) -> None:
    """Surface a trailing redraw's crash in the logs (no dependency on
    bot_state, which imports this module)."""
    if not task.cancelled() and task.exception() is not None:
        logging.error("Trailing panel redraw crashed", exc_info=task.exception())


async def drain() -> None:
    """Wait for every pending trailing redraw (tests and shutdown).

    Prunes finished tasks itself rather than relying on the done-callback:
    that callback is only *scheduled* when a task finishes, and awaiting an
    already-finished task doesn't yield, so a loop waiting for the callback
    to empty the set spun forever.
    """
    while True:
        _trailing_tasks.difference_update([t for t in _trailing_tasks if t.done()])
        if not _trailing_tasks:
            return
        await asyncio.wait(list(_trailing_tasks))
