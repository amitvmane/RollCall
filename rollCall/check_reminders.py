from utils.tasks import spawn as _spawn
import asyncio
import calendar
import logging
from datetime import datetime, timedelta

import pytz

from bot_state import bot, _esc_md, send_long
from db import (
    get_all_scheduled_templates,
    update_template_last_scheduled_date, get_all_chat_ids,
    clear_rollcall_reminder,
    update_chat_group_name,
    get_pending_scheduled_rollcalls, mark_scheduled_rollcall_fired,
    get_or_create_chat,
)

logging.basicConfig(
    format='%(asctime)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)

# Registry to track active reminder loops per chat_id to prevent duplicates
_active_loops = set()

# Date (UTC, YYYY-MM-DD) of the last group-name refresh sweep, so it runs at
# most once a day. Group titles change rarely, so a daily check is plenty.
_last_group_name_refresh = None


async def _refresh_all_group_names():
    """Once-a-day sweep: fetch each chat's current Telegram title and persist it
    if it changed. Best-effort — a failure on one chat never aborts the sweep,
    and the whole thing is skipped silently if Telegram is unreachable."""
    from identity_space import is_local_chat
    chat_ids = [c for c in get_all_chat_ids() if not is_local_chat(c)]   # web-only: no title to ask for
    updated = 0
    for chat_id in chat_ids:
        try:
            chat_info = await bot.get_chat(chat_id)
            title = chat_info.title or chat_info.first_name
            if title:
                update_chat_group_name(chat_id, title)
                updated += 1
        except Exception:
            # Private chats, kicked-from groups, transient API errors — skip.
            logging.debug("[group-name-refresh] skipped chat %s", chat_id)
        # Gentle pacing so a large install doesn't burst the Telegram API.
        await asyncio.sleep(0.2)
    logging.info(
        f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] "
        f"[group-name-refresh] swept {len(chat_ids)} chat(s), updated {updated}"
    )



def _reminder_text(rc, rc_number, hours) -> str:
    """'Gentle reminder!' plus the game's details (services.common.rollcall_details)."""
    from services.common import rollcall_details_text, rollcall_name
    h = f"{hours} hour" + ("" if str(hours) in ("1", "1.0") else "s")
    return f"⏰ Gentle reminder! {rollcall_name(rc, rc_number)} is {h} away.\n{rollcall_details_text(rc)}"

def _ensure_aware(dt, tz):
    """Return dt as tz-aware; localize naive datetimes using the given tz.

    DST cutover handling (matters for chats in DST-observing zones —
    Europe, parts of North America, etc.; harmless no-op for India and
    other no-DST zones):

      - Unambiguous time: localize directly. ~99.99% of cases.
      - Ambiguous fall-back time (e.g. 1:30am on the day clocks fall back
        from 2:00am to 1:00am — 1:30am occurs twice):
          pytz raises AmbiguousTimeError on is_dst=None. We pick
          is_dst=True, which corresponds to the EARLIER wall-time
          occurrence (still in daylight time, before the clock change).
          Matches a user's natural reading of "1:30am Sunday" as the
          first 1:30am they'd encounter that morning.
      - Non-existent spring-forward time (e.g. 2:30am on the day clocks
        skip from 2:00am to 3:00am — 2:30am never exists):
          pytz raises NonExistentTimeError on is_dst=None. We pick
          is_dst=False, which interprets the time as standard, giving
          the post-jump real moment (effectively maps 2:30am → 3:30am
          local wall time on that day). The "missing" hour was skipped,
          so fire at the next real wall-time slot rather than silently
          dropping the run.

    Old behavior was a bare-except → is_dst=False fallback for both
    cases, which firstly fired ambiguous times at the LATER occurrence
    (off by an hour from user expectation) and obscured what was
    actually happening. Now each case is handled by its own typed
    exception and documented.
    """
    if dt is None or dt.tzinfo is not None:
        return dt
    try:
        return tz.localize(dt, is_dst=None)
    except pytz.AmbiguousTimeError:
        # Fall-back cutover — pick the earlier of the two valid
        # interpretations so a scheduled 1:30am rollcall fires at the
        # first 1:30am of the day, not the second.
        return tz.localize(dt, is_dst=True)
    except pytz.NonExistentTimeError:
        # Spring-forward — the wall time the user typed never happened.
        # is_dst=False maps it to the equivalent post-jump moment so we
        # fire at the next real time slot instead of skipping the run.
        logging.warning(
            f"[_ensure_aware] non-existent local time {dt.isoformat()} in {tz}; "
            "interpreting as standard-time equivalent (post-DST-jump)"
        )
        return tz.localize(dt, is_dst=False)
    except Exception:
        # Defensive last-resort — same fallback the old code used.
        # Should never reach here in practice.
        logging.exception(f"[_ensure_aware] unexpected localize failure for {dt} in {tz}")
        return tz.localize(dt, is_dst=False)


def _now_truncated(tz):
    """Current time in tz, truncated to the minute, without ever leaving
    the tz-aware domain.

    datetime.now(tz) is already correctly aware. The old code round-tripped
    it through a naive string (strftime → strptime → tz.localize with no
    is_dst argument, which pytz defaults to is_dst=False) just to drop
    seconds/microseconds. During the one hour a year when clocks fall back,
    that round-trip is lossy: the wall-clock string alone can't say which of
    the two real occurrences "now" actually is, so re-localizing without
    is_dst silently normalizes to the LATER (standard-time) one — off by up
    to an hour from the real instant, which throws off every finalizeDate /
    reminder-time comparison in check() during that hour. Truncating with
    .replace() instead never leaves the aware domain, so there's nothing to
    relocalize and no ambiguity to resolve.
    """
    return datetime.now(tz).replace(second=0, microsecond=0)


async def _dm_non_responders(chat_id: int, rc_number: int, title: str, when_phrase: str) -> None:
    """Best-effort DM to every non-voter for this rollcall (admin opt-in via
    /remind_before_close or /remind_after_open). Reuses the same
    "who hasn't voted" computation auto-buzz already relies on
    (services.lists.get_non_responders) rather than a second query.

    Per-DM failure is silent (mirrors bot_state._dm_promoted_real_user) —
    no group fallback per failed send, which would spam the group once per
    member who's never started the bot at any real group size.
    """
    try:
        from services import lists as lists_svc
        svc = lists_svc.get_non_responders(chat_id, rc_number - 1)
        candidates = svc.get("candidates") or []
    except Exception:
        logging.exception(f"[reminder-dm] get_non_responders failed for chat {chat_id}")
        candidates = []
    # Guests with no Telegram who follow the group on the web as a named
    # guest — never in the candidates, which are Telegram members only.
    # First, and before the no-members return: every member having voted
    # says nothing about the guests.
    from services import push as push_svc
    from rollcall_manager import manager
    await push_svc.notify_guests_not_voted(
        chat_id, manager.get_rollcall(chat_id, rc_number - 1),
        f"⏰ {title}", f"You haven't voted yet — it {when_phrase}. Tap to vote.",
        tag=f"remind-{rc_number}",
    )
    if not candidates:
        return
    from services import buzz_mute
    buzz_mute.record(chat_id, svc.get("rollcall_ids") or [], [c.get("user_id") for c in candidates])
    sent = 0
    for c in candidates:
        uid = c.get("user_id")
        if not isinstance(uid, int):
            continue  # proxies aren't DM-able
        try:
            await bot.send_message(
                uid,
                f"⏰ You haven't voted yet for *{_esc_md(title)}* — it {when_phrase}. /in, /out, or /maybe?",
                parse_mode="Markdown",
            )
            sent += 1
        except Exception:
            logging.warning(f"[reminder-dm] failed to DM user {uid} (chat {chat_id})")
    logging.info(
        f"[reminder-dm] sent {sent}/{len(candidates)} DM(s) for rollcall #{rc_number} in chat {chat_id}"
    )
    # Same reminder to the same people in the web app, for members who vote
    # there and never started the bot (whose DM above just failed).
    await push_svc.notify_users(
        chat_id, [c.get("user_id") for c in candidates],
        f"⏰ {title}", f"You haven't voted yet — it {when_phrase}. Tap to vote.",
        tag=f"remind-{rc_number}",
    )


def _number_now(chat_id: int, rollcall):
    """This rollcall's display number right now, or None if it has closed."""
    from rollcall_manager import manager
    for i, rc in enumerate(manager.get_rollcalls(chat_id)):
        if rc is rollcall:
            return i + 1
    return None


async def check(rollcalls, timezone, chat_id):
    from rollcall_manager import manager
    while True:
        # BUG13: always refresh from manager so additions/removals by /erc are visible
        rollcalls = manager.get_rollcalls(chat_id)
        if len(rollcalls) == 0:
            break

        # /timezone may have changed since the last pass.
        timezone = manager.get_chat(chat_id).get("timezone") or timezone

        for rollcall in list(rollcalls):
            try:
                # Looked up now, and again after anything awaited below: a
                # rollcall closing meanwhile (this pass auto-closing an
                # earlier one, or /erc) renumbers the rest — a number worked
                # out at the start of the pass then named another rollcall.
                rc_number = _number_now(chat_id, rollcall)
                if rc_number is None:
                    continue

                tz = pytz.timezone(timezone)
                now_date = _now_truncated(tz)

                # ── After-open DM reminder ──────────────────────────────────
                # Unlike everything below, this must run for rollcalls with
                # NO finalizeDate too (it's keyed off createdDate, not a
                # close time) -- so it runs before the finalizeDate gate,
                # not after it.
                try:
                    if not getattr(rollcall, "reminder_after_open_sent", False):
                        # NOT manager.get_chat(chat_id): that cache dict is
                        # populated once with a fixed 6-field subset (see
                        # RollCallManager.get_chat) that doesn't include this
                        # setting, so it would always read as unset/0 no
                        # matter what the admin configured. A fresh DB read
                        # is cheap here (once per rollcall per 60s tick).
                        chat_cfg = get_or_create_chat(chat_id)
                        after_open_hours = int(chat_cfg.get("reminder_after_open_hours") or 0)
                        if after_open_hours > 0:
                            # createdDate is a UTC system timestamp (DB
                            # default CURRENT_TIMESTAMP), NOT local wall-clock
                            # time like finalizeDate is -- _ensure_aware would
                            # wrongly localize it AS local time, shifting it
                            # by the chat's UTC offset. Localize as UTC
                            # instead; comparing aware datetimes works
                            # correctly across zones without converting to tz.
                            created_dt = rollcall.createdDate
                            if created_dt.tzinfo is None:
                                created_dt = pytz.UTC.localize(created_dt)
                            if now_date >= created_dt + timedelta(hours=after_open_hours):
                                rollcall.reminder_after_open_sent = True
                                rc_db_id_a = getattr(rollcall, "db_id", None) or getattr(rollcall, "id", None)
                                if rc_db_id_a is not None:
                                    try:
                                        from db import update_rollcall
                                        update_rollcall(rc_db_id_a, reminder_after_open_sent=1)
                                    except Exception:
                                        logging.exception("Failed to persist reminder_after_open_sent")
                                await _dm_non_responders(chat_id, rc_number, rollcall.title, "just opened")
                except Exception:
                    logging.exception("Error in after-open reminder DM")

                rc_number = _number_now(chat_id, rollcall)
                if rc_number is None or rollcall.finalizeDate is None:
                    continue

                # BUG12: ensure finalizeDate is tz-aware before any comparison
                finalize_dt = _ensure_aware(rollcall.finalizeDate, tz)

                # ── Smart buzz escalation ─────────────────────────────────────
                # Ping only non-voters N hours before finalize (admin opt-in via
                # /auto_buzz). Fires once per rollcall; the flag is persisted so
                # a restart can't re-ping. Skipped when the IN list is full.
                try:
                    if not getattr(rollcall, "auto_buzz_sent", False):
                        # get_or_create_chat, not manager.get_chat -- see the
                        # after-open reminder block above for why.
                        chat_cfg = get_or_create_chat(chat_id)
                        buzz_hours = int(chat_cfg.get("auto_buzz_hours") or 0)
                        if buzz_hours > 0 and finalize_dt - timedelta(hours=buzz_hours) <= now_date < finalize_dt:
                            rollcall.auto_buzz_sent = True
                            rc_db_id_b = getattr(rollcall, "db_id", None) or getattr(rollcall, "id", None)
                            if rc_db_id_b is not None:
                                try:
                                    from db import update_rollcall
                                    update_rollcall(rc_db_id_b, auto_buzz_sent=1)
                                except Exception:
                                    logging.exception("Failed to persist auto_buzz_sent")
                            is_full = (
                                rollcall.inListLimit is not None
                                and len(rollcall.inList) >= rollcall.inListLimit
                            )
                            if not is_full:
                                from services import lists as lists_svc
                                from handlers.lists import _build_mention_list
                                svc = lists_svc.get_non_responders(chat_id, rc_number - 1)
                                candidates = svc.get("candidates") or []
                                if candidates:
                                    mentions = _build_mention_list(candidates)
                                    await bot.send_message(
                                        chat_id,
                                        f"⏰ Hey {mentions}\n\n"
                                        f"*{_esc_md(rollcall.title)}* closes in ~{buzz_hours}h — have you voted?",
                                        parse_mode="Markdown",
                                    )
                                    logging.info(
                                        f"[auto-buzz] pinged {len(candidates)} non-voter(s) for "
                                        f"rollcall #{rc_number} in chat {chat_id}"
                                    )
                                    from services import buzz_mute
                                    buzz_mute.record(chat_id, svc.get("rollcall_ids") or [],
                                                     [c.get("user_id") for c in candidates])
                except Exception:
                    logging.exception("Error in auto-buzz escalation")

                rc_number = _number_now(chat_id, rollcall)
                if rc_number is None:
                    continue

                # ── Before-close DM reminder ────────────────────────────────
                # Same window/one-shot shape as auto-buzz above, but DMs each
                # non-voter individually (admin opt-in via
                # /remind_before_close) instead of @-mentioning them in the
                # group. Independent toggle/flag from auto-buzz — a chat can
                # run either, both, or neither.
                try:
                    if not getattr(rollcall, "reminder_before_close_sent", False):
                        # get_or_create_chat, not manager.get_chat -- see the
                        # after-open reminder block above for why.
                        chat_cfg = get_or_create_chat(chat_id)
                        before_close_hours = int(chat_cfg.get("reminder_before_close_hours") or 0)
                        if (before_close_hours > 0
                                and finalize_dt - timedelta(hours=before_close_hours) <= now_date < finalize_dt):
                            rollcall.reminder_before_close_sent = True
                            rc_db_id_c = getattr(rollcall, "db_id", None) or getattr(rollcall, "id", None)
                            if rc_db_id_c is not None:
                                try:
                                    from db import update_rollcall
                                    update_rollcall(rc_db_id_c, reminder_before_close_sent=1)
                                except Exception:
                                    logging.exception("Failed to persist reminder_before_close_sent")
                            await _dm_non_responders(
                                chat_id, rc_number, rollcall.title, f"closes in ~{before_close_hours}h"
                            )
                except Exception:
                    logging.exception("Error in before-close reminder DM")

                rc_number = _number_now(chat_id, rollcall)
                if rc_number is None or rollcall.finalizeDate is None:
                    continue
                # A close time changed while the pings above were going out.
                finalize_dt = _ensure_aware(rollcall.finalizeDate, tz)

                if rollcall.reminder is not None:
                    reminder_time = finalize_dt - timedelta(hours=int(rollcall.reminder))
                    if now_date >= reminder_time:
                        reminder_hours = rollcall.reminder
                        # Clear (and persist the clear) BEFORE the send. The
                        # auto-close below is gated on `reminder is None`, so
                        # a send that raises (Telegram down) used to leave the
                        # reminder set forever — retried every tick, and the
                        # rollcall never auto-closed. A lost reminder is
                        # cosmetic; a rollcall that never closes is not.
                        # Persisting also stops a restart re-firing it.
                        rollcall.reminder = None
                        rc_db_id = getattr(rollcall, "db_id", None) or getattr(rollcall, "id", None)
                        if rc_db_id is not None:
                            try:
                                clear_rollcall_reminder(rc_db_id)
                            except Exception:
                                logging.exception(
                                    f"Failed to persist reminder clear for rollcall {rc_db_id}; "
                                    "a bot restart before close could re-fire the reminder"
                                )
                        if now_date < finalize_dt:
                            logging.info(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Sending reminder for rollcall #{rc_number}: {rollcall.title}")
                            try:
                                await bot.send_message(
                                    chat_id,
                                    _reminder_text(rollcall, rc_number, reminder_hours)
                                )
                            except Exception:
                                logging.exception(
                                    f"[reminder] Failed to send reminder for rollcall #{rc_number} in chat {chat_id} "
                                    "(cleared anyway so auto-close still runs)"
                                )
                            continue
                        # Past the event already (bot was down through the
                        # reminder window) — "N hour/s away" would be a lie.
                        # Drop it and fall through to auto-close this tick.
                        logging.info(
                            f"[reminder] Skipping stale reminder for rollcall #{rc_number} in chat {chat_id}: "
                            "close time already passed"
                        )

                if rollcall.finalizeDate is not None and rollcall.reminder is None:
                    if now_date >= finalize_dt:
                        # Take the same lock /erc uses so we don't race with a
                        # concurrent manual end (which would double-send the
                        # finish text and ghost prompt).
                        async with manager.get_chat_write_lock(chat_id):
                            current_rcs = manager.get_rollcalls(chat_id)
                            if rollcall not in current_rcs:
                                # /erc beat us to it — nothing left to do.
                                continue
                            # Recompute rc_number in case /erc on another
                            # rollcall renumbered the list while we waited.
                            rc_number = current_rcs.index(rollcall) + 1

                            logging.info(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Auto-closing rollcall #{rc_number}: {rollcall.title}")

                            rc_db_id = getattr(rollcall, "db_id", None) or getattr(rollcall, "id", None)

                            # Build finish text before any state changes.
                            finish_text = None
                            if not manager.get_shh_mode(chat_id):
                                finish_text = rollcall.finishList().replace('__RCID__', str(rc_number))
                                finish_text = f"{finish_text}\n\n🕐 Auto-closed at scheduled time"

                            # ── Commit DB close and in-memory teardown FIRST, via the same
                            # service /erc uses — streaks, stats, badges, and panel-id
                            # renumber are no longer reimplemented here. If the Telegram
                            # sends below fail (network outage, timeout), the rollcall is
                            # already properly ended — next check won't retry.
                            # ended_by_user_id=0 is a sentinel for "the scheduler, not a
                            # human admin" — log_admin_action stores it as a plain int column,
                            # no FK to violate.
                            from services import rollcalls as rollcalls_svc
                            result = await rollcalls_svc.end_rollcall(
                                chat_id, rc_number - 1,
                                ended_by_user_id=0, ended_by_name="Scheduler", ended_by_username=None,
                            )

                            if rollcall in rollcalls:
                                rollcalls.remove(rollcall)

                            rollcall.finalizeDate = None

                            # Panel bookkeeping (pop + renumber) under the lock, like /erc.
                            from handlers.lifecycle import _close_panel_bookkeeping, _post_end_cleanup
                            panel_msg_id = _close_panel_bookkeeping(chat_id, rc_number, result, rc_db_id)

                        # ── Telegram messages after releasing the lock ─────────────
                        # Best-effort (the DB close is committed), and outside the lock
                        # so no vote in this chat waits while a send rides out a rate limit.
                        # Remove vote buttons from the existing panel message.
                        if panel_msg_id:
                            try:
                                await bot.edit_message_reply_markup(chat_id, panel_msg_id, reply_markup=None)
                            except Exception:
                                pass  # Message may have been deleted; non-fatal

                        if finish_text:
                            try:
                                await send_long(chat_id, finish_text)
                            except Exception:
                                logging.exception(
                                    f"[auto-close] Failed to send close message for rollcall #{rc_number} "
                                    "(rollcall is ended in DB — message will not be retried)"
                                )

                        # Badges, dues-aware penalty panel / classic ghost prompt, and
                        # renumbered-rollcall announcements — same path /erc uses, so a
                        # dues-enabled group gets the settlement panel here too instead
                        # of the old ghost-only prompt it used to silently miss.
                        # retired=None: buttons were stripped just above.
                        await _post_end_cleanup(chat_id, rc_number, result, rc_title=rollcall.title,
                                                retired=None)

                        continue

            except Exception:
                logging.exception("Error processing rollcall reminder")

        # Same predicate ensure_reminder_loop / resume use to decide a loop is
        # needed. No await between this check and start()'s finally clearing
        # _active_loops, so a rollcall started concurrently can't slip
        # between "loop decides to stop" and "loop is gone".
        if not _loop_needed(chat_id, manager.get_rollcalls(chat_id)):
            break

        await asyncio.sleep(60)


def _loop_needed(chat_id, rollcalls) -> bool:
    """Does this chat need its per-chat reminder loop running?

    Yes if any open rollcall has a close time (auto-close, /srr, auto-buzz,
    before-close DMs), OR the chat has /remind_after_open on and some open
    rollcall hasn't had its after-open DM yet. The second half matters for
    rollcalls with NO close time: /remind_after_open is promised to work for
    those, and it lives in this loop — which used to exit (or never start)
    as soon as no rollcall had a finalizeDate, so the DM never went out.
    """
    if not rollcalls:
        return False
    if any(rc.finalizeDate is not None for rc in rollcalls):
        return True
    if all(getattr(rc, "reminder_after_open_sent", False) for rc in rollcalls):
        return False
    try:
        return int(get_or_create_chat(chat_id).get("reminder_after_open_hours") or 0) > 0
    except Exception:
        logging.exception(f"[reminder-loop] could not read after-open setting for chat {chat_id}")
        return False


def ensure_reminder_loop(chat_id, tzname=None) -> bool:
    """Make sure the chat's reminder/auto-close loop is running if it needs
    to be. THE one way to kick the loop after anything that creates a
    rollcall, sets a close time, or turns on /remind_after_open.

    Called from the service layer (services.rollcalls.start_rollcall,
    services.templates.start_template) so every surface — Telegram, web,
    REST, scheduler — gets it. It used to be N call sites each remembering
    to spawn start(); the web/REST start paths forgot, and a rollcall
    started there with a close time never auto-closed until a restart.

    Idempotent: a no-op when a loop is already active for the chat (start()
    also guards on _active_loops), or when nothing needs one. Returns True
    iff a new loop task was scheduled. Sync on purpose — callable from sync
    service code, as long as an event loop is running.
    """
    from rollcall_manager import manager

    if chat_id in _active_loops:
        return False
    rollcalls = manager.get_rollcalls(chat_id)
    if not _loop_needed(chat_id, rollcalls):
        return False
    if not tzname:
        try:
            tzname = manager.get_chat(chat_id).get("timezone", "Asia/Kolkata")
        except Exception:
            tzname = "Asia/Kolkata"
    try:
        pytz.timezone(tzname)
    except Exception:
        tzname = "Asia/Kolkata"
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False  # no loop (sync caller outside the bot) — resume_reminder_loops covers boot
    _spawn(start(rollcalls, tzname, chat_id))
    return True


async def start(rollcalls, timezone, chat_id):
    """
    Start the reminder/auto-close loop for a specific chat.
    Safe to call multiple times; will not start duplicate loops.
    """
    if chat_id in _active_loops:
        logging.debug(f"Reminder loop already active for chat {chat_id}")
        return

    try:
        _active_loops.add(chat_id)
        current_sec = int(datetime.now().strftime("%S"))
        delay = 60 - current_sec
        if delay == 60:
            delay = 0
        await asyncio.sleep(delay)
        logging.info(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Starting reminder check for chat {chat_id}")
        await check(rollcalls, timezone, chat_id)
    except Exception:
        logging.exception("Unexpected error in reminder loop")
    finally:
        _active_loops.discard(chat_id)
        logging.info(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Reminder loop finished for chat {chat_id}")


async def resume_reminder_loops():
    """On startup, restart reminder loops for all chats whose open rollcalls
    need one (a finalizeDate, or a pending /remind_after_open DM).
    Called once from runner.py to recover state after a bot restart.
    """
    from rollcall_manager import manager

    chat_ids = get_all_chat_ids()
    resumed = 0
    for chat_id in chat_ids:
        try:
            chat = manager.get_chat(chat_id)
            rollcalls = manager.get_rollcalls(chat_id)
            if _loop_needed(chat_id, rollcalls):
                tzname = chat.get("timezone", "Asia/Kolkata")
                # utils.tasks.spawn keeps the task alive and logs its exception.
                _spawn(start(rollcalls, tzname, chat_id))
                resumed += 1
                logging.info(
                    f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] "
                    f"Resumed reminder loop for chat {chat_id} ({len(rollcalls)} active rollcall(s))"
                )
        except Exception:
            logging.exception(f"Error resuming reminder loop for chat {chat_id}")
    logging.info(
        f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] "
        f"Startup: resumed {resumed} reminder loop(s) across {len(chat_ids)} chat(s)"
    )


async def _warn_unsettled_dues(chat_id: int):
    """Dues hygiene for scheduled templates: warn when a schedule fires on
    top of earlier games whose books were never closed — otherwise unsettled
    games silently stack up week after week. Best-effort: must never block
    the last_scheduled_date stamp in the caller."""
    try:
        import db as _db
        if not _db.get_or_create_chat(chat_id).get("dues_enabled"):
            return
        unsettled = _db.get_unsettled_rollcalls(chat_id)
        if not unsettled:
            return
        n = len(unsettled)
        # Persists until an admin settles up — a daily template would
        # otherwise repost this every single day it fires. Log every
        # occurrence; only post to the group at most once a day.
        logging.warning(
            "[scheduler] chat %s has %d unsettled game(s) at auto-start time", chat_id, n,
        )
        from bot_state import _should_notify_group, _mark_group_notified
        if not _should_notify_group(chat_id, "unsettled_dues"):
            return
        from handlers.dues import _send_unsettled_picker
        await _send_unsettled_picker(
            chat_id, unsettled,
            f"⚠️ {n} earlier game{'s have' if n != 1 else ' has'} unsettled dues "
            "— settle before this new one piles on:",
        )
        # Only stamp the cooldown once the send above actually succeeded —
        # otherwise a failed send (network blip, Telegram outage) would
        # silently arm the 24h window with nothing delivered.
        _mark_group_notified(chat_id, "unsettled_dues")
    except Exception:
        logging.exception(f"[scheduler] unsettled-dues warning failed for chat {chat_id}")


async def _auto_start_from_template(chat_id: int, tmpl: dict, stamp_date: str = None) -> bool:
    """Create a rollcall from a scheduled template and announce it to the group.

    Returns True if a rollcall was actually created, False if auto-start was
    skipped (currently: the 3-active-rollcalls cap). Skips never stamp —
    marking today as "fired" when nothing was actually started would lose
    that occurrence until the next scheduled date instead of retrying once
    the cap clears.

    If `stamp_date` is given, last_scheduled_date is recorded *before* the
    rollcall is created (not by the caller afterward) — this is the
    scheduler's idempotency claim. A crash between creating the rollcall and
    stamping it "fired" would otherwise leave the row looking un-fired, so a
    restart picks the same due template back up and double-fires it. Stamping
    first means a mid-creation crash instead skips that one occurrence (fixed
    at the next scheduled date) — a missed rollcall is recoverable by hand;
    a silent duplicate is not. Callers that don't track scheduling (e.g. the
    manual "start now" button) simply omit stamp_date and get the old
    unstamped behavior.
    """
    from rollcall_manager import manager

    chat = manager.get_chat(chat_id)
    tzname = chat.get("timezone", "Asia/Kolkata")
    try:
        pytz.timezone(tzname)
    except Exception:
        tzname = "Asia/Kolkata"

    rollcalls = manager.get_rollcalls(chat_id)
    if len(rollcalls) >= 3:
        # Persistent condition an admin has to resolve (end one of the 3
        # open rollcalls) — a daily/frequent template stuck on this would
        # otherwise repost the identical warning every time it fires. Log
        # every occurrence; only post to the group at most once a day.
        logging.warning(
            "[scheduler] Could not auto-start template '%s' for chat %s: "
            "maximum 3 active rollcalls already open.", tmpl['name'], chat_id,
        )
        from bot_state import _should_notify_group, _mark_group_notified
        if _should_notify_group(chat_id, f"max_rollcalls:{tmpl['name']}"):
            try:
                await bot.send_message(
                    chat_id,
                    f"⚠️ Could not auto-start template '{tmpl['name']}': maximum 3 active rollcalls already open. "
                    "End one with /erc to let the next auto-start through."
                )
                # Only stamp on a successful send — see _should_notify_group's
                # docstring for why this can't happen before the send.
                _mark_group_notified(chat_id, f"max_rollcalls:{tmpl['name']}")
            except Exception:
                logging.exception(
                    f"[scheduler] Failed to send max-rollcalls warning for chat {chat_id}"
                )
        return False

    if stamp_date is not None:
        if not update_template_last_scheduled_date(chat_id, tmpl["name"], stamp_date):
            # Compare-and-swap lost: another process already claimed this
            # occurrence (or this template) for stamp_date. Skip — firing
            # here too would double-create the rollcall.
            logging.info(
                "[scheduler] Skipping auto-start for template '%s' chat %s — "
                "already claimed for %s by another process/tick.",
                tmpl["name"], chat_id, stamp_date,
            )
            return False

    # Build through the same helper /start_template and the one-time scheduled
    # path use. This used to be a hand-written copy, and it had drifted: it
    # handled event_day/event_time but never gained the offset_* fallback, so
    # a recurring template configured with offsets auto-opened with
    # finalizeDate=None — and the reminder loop below skips a rollcall with no
    # close time, so it never auto-closed.
    from services.templates import build_rollcall_from_template
    from db import log_admin_action

    title = tmpl.get("title") or tmpl["name"]
    rc = build_rollcall_from_template(chat_id, tmpl, title)

    # Auto-starts are admin actions too — the manual path has always logged
    # one, so /audit_log showed a gap wherever the scheduler did the work.
    log_admin_action(chat_id, 0, "(scheduled)", "start_template",
                     target_name=tmpl["name"], details=title)

    rc_index = len(rollcalls) - 1  # 0-based; rc was just appended by add_rollcall
    rc_number = rc_index + 1       # 1-based display number

    # Send the full rollcall panel with inline vote buttons.
    # Both attempts are best-effort: a network outage must not prevent
    # last_scheduled_date from being stamped (which would cause duplicates).
    try:
        from handlers.lifecycle import get_status_keyboard, record_panel, _build_panel_text
        markup = await get_status_keyboard(rc_number, chat_id)
        text = _build_panel_text(rc, rc_number)
        sent = await bot.send_message(chat_id, text, reply_markup=markup, parse_mode=None)
        record_panel(chat_id, rc_number, rc, sent.message_id, drawn=(text, markup))
    except Exception:
        # Fallback: plain text announcement if panel send fails.
        # Wrapped in its own try/except so a second network error doesn't
        # propagate and skip update_template_last_scheduled_date in the caller.
        close_info = ""
        if rc.finalizeDate:
            close_info = f"\nCloses: {rc.finalizeDate.strftime('%A, %d %b at %H:%M')}"
        from bot_state import _esc_md
        try:
            await bot.send_message(
                chat_id,
                f"📋 *{_esc_md(title)}* rollcall is now open!{close_info}\nVote with /in or /out.",
                parse_mode="Markdown"
            )
        except Exception:
            logging.exception(
                f"[scheduler] Failed to announce auto-started rollcall '{title}' for chat {chat_id}"
            )

    # The one-time "not set yet" note, as after /src (best-effort).
    from handlers.lifecycle import post_setup_note
    await post_setup_note(chat_id, rc_number)

    await _warn_unsettled_dues(chat_id)

    logging.info(
        f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] "
        f"Auto-started template '{tmpl['name']}' for chat {chat_id}"
    )

    # Ensure the reminder/auto-close loop is running for this new rollcall
    ensure_reminder_loop(chat_id, tzname)

    return True


# Catch-up window: if the loop's iteration drifts past the exact scheduled
# minute (event-loop pressure, slow telegram API calls in a previous
# iteration, or a bot restart that landed just after the schedule time),
# still fire as long as we're within this many minutes after the scheduled
# time and haven't fired today. 30 minutes is conservative enough to never
# fire a "stale" rollcall but generous enough to absorb any realistic skew.
SCHEDULE_CATCHUP_MINUTES = 30

# Multi-day catch-up: if the bot was down and missed a scheduled run, fire
# it on restart as long as the miss was within this many days.
SCHEDULE_CATCHUP_DAYS = 2


def _parse_hhmm(raw):
    """Parse a schedule_time string into (hour, minute). Tolerates "9:00",
    "09:00", "9:5", "09:05" — all are valid clock times even though only the
    last is zero-padded. Returns None on any garbage so the caller can skip
    rather than crash."""
    if not raw:
        return None
    try:
        sh, sm = raw.strip().split(":")
        h, m = int(sh), int(sm)
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except (ValueError, AttributeError):
        pass
    return None


def _matches_recurrence(candidate_date, schedule_day, recurrence_type, last_scheduled_date):
    """Pure day-matching predicate: does `candidate_date` (a date, not a
    datetime) match this schedule's recurrence pattern? No catch-up-window
    or already-fired-today logic here — that's _is_due_now's concern
    ("is it due RIGHT NOW"); this only answers "would this calendar date
    match", which is also what next_occurrence_datetime (below, backs
    /calendar) needs and _is_due_now doesn't otherwise expose standalone.

    last_scheduled_date: "YYYY-MM-DD" string or None — only consulted for
    biweekly (the 14-days-since-last-fire gate); ignored otherwise.
    """
    if recurrence_type == "monthly":
        try:
            target_day = int(schedule_day)
        except (ValueError, TypeError):
            return False
        # Clamp to the last day of the month — a schedule set for day
        # 29/30/31 must still match (on the month's last day) in months
        # that don't have that many days.
        last_day_of_month = calendar.monthrange(candidate_date.year, candidate_date.month)[1]
        target_day = min(target_day, last_day_of_month)
        return candidate_date.day == target_day

    if recurrence_type == "daily":
        return True

    if candidate_date.strftime("%A").lower() != (schedule_day or "").lower():
        return False

    if recurrence_type == "biweekly" and last_scheduled_date:
        try:
            last_dt = datetime.strptime(last_scheduled_date, "%Y-%m-%d").date()
            if (candidate_date - last_dt).days < 14:
                return False
        except (ValueError, TypeError):
            return False

    return True


def _is_due_now(schedule_time, schedule_day, last_date, now, recurrence_type):
    """Return True iff this template's schedule should fire on the current
    iteration. Centralises the day/time/catch-up/dedupe logic for all three
    recurrence types so we can't drift between them again.

    Catch-up semantics: we treat the schedule as due if the chat's clock has
    crossed the scheduled minute (within SCHEDULE_CATCHUP_MINUTES) AND we
    haven't fired today AND day-of-week/day-of-month matches (delegated to
    _matches_recurrence).

    Old code did exact-minute string equality on now.strftime('%H:%M') ==
    schedule_time. Any iteration that skipped the target minute (drift
    accumulating over hours, an iteration that took >60s, or a bot restart
    landing past the schedule) silently lost the entire week's run. This
    function eliminates that whole class of bug.
    """
    hm = _parse_hhmm(schedule_time)
    if hm is None:
        return False
    sh, sm = hm
    today_date_str = now.strftime("%Y-%m-%d")

    # Already fired today — never fire twice.
    if last_date == today_date_str:
        return False

    scheduled_dt = now.replace(hour=sh, minute=sm, second=0, microsecond=0)

    # Too early — clock hasn't reached the scheduled time yet.
    if now < scheduled_dt:
        return False
    # Too late — outside the catch-up window. Avoid firing a stale rollcall
    # hours after its time has passed (e.g. bot was down all day).
    if (now - scheduled_dt).total_seconds() > SCHEDULE_CATCHUP_MINUTES * 60:
        return False

    return _matches_recurrence(now.date(), schedule_day, recurrence_type, last_date)


def next_occurrence_datetime(tz, schedule_time, schedule_day, recurrence_type,
                              last_scheduled_date=None, horizon_days=60):
    """First future tz-aware datetime matching this schedule, starting from
    now — backs /calendar's "next occurrence" display for recurring
    templates.

    Brute-forces candidate calendar dates day by day and reuses
    _matches_recurrence rather than a second, independently-derived "next
    date" formula, so this can't silently drift from what the scheduler
    will actually do — check_reminders.py has direct history of exactly
    that class of bug (_localize_safe vs _ensure_aware once diverging on
    DST handling).

    horizon_days=60 comfortably covers monthly (max ~31-day gap) and
    biweekly (14-day gap) worst cases. Returns None if nothing matches
    within the horizon (malformed schedule_day/time).
    """
    hm = _parse_hhmm(schedule_time)
    if hm is None:
        return None
    sh, sm = hm
    now = datetime.now(tz)
    for offset in range(horizon_days):
        candidate = (now + timedelta(days=offset)).date()
        if not _matches_recurrence(candidate, schedule_day, recurrence_type, last_scheduled_date):
            continue
        candidate_dt = tz.localize(datetime(candidate.year, candidate.month, candidate.day, sh, sm))
        if candidate_dt >= now:
            return candidate_dt
    return None


def _missed_within_days(schedule_day, schedule_time, last_date, now, max_days):
    """Return True if a weekly template missed its scheduled run within max_days.

    Used for outage/cap catch-up: if the weekly run was missed — earlier
    today past the 30-minute window (bot down 08:30-10:00 for a 09:00
    slot), yesterday, or the day before — fire it now. Biweekly and monthly
    templates are excluded — their cadence is long enough that a 2-day
    catch-up window could legitimately double-fire.

    Dedupe is `last_date >= missed date`, not equality: a catch-up fire is
    stamped with the day it actually ran (today), which is later than the
    occurrence it made up for. Equality never matched that stamp, so a
    Sunday miss fired Monday 00:00 and then AGAIN Tuesday 00:00 (Sunday is
    still in the 2-day window and "Monday" != "Sunday").
    """
    hm = _parse_hhmm(schedule_time)
    if hm is None:
        return False
    sh, sm = hm
    for delta in range(0, max_days + 1):
        past = now - timedelta(days=delta)
        if past.strftime("%A").lower() != (schedule_day or "").lower():
            continue
        past_date_str = past.strftime("%Y-%m-%d")
        if last_date and last_date >= past_date_str:
            return False  # That occurrence (or a later one) already fired
        past_scheduled_dt = past.replace(hour=sh, minute=sm, second=0, microsecond=0)
        if now > past_scheduled_dt:
            return True
    return False


def stale_occurrence_date(now, schedule_time, schedule_day, recurrence_type):
    """Most recent occurrence of this schedule that the scheduler would
    still catch up on but that is already too late to be wanted — i.e. its
    slot passed more than SCHEDULE_CATCHUP_MINUTES ago, today or (weekly)
    within SCHEDULE_CATCHUP_DAYS. "YYYY-MM-DD" or None.

    Used when a schedule is created or changed: a newly configured slot
    starts from now, it doesn't owe a fire for a moment that passed before
    it existed. Only weekly has an after-the-window catch-up
    (_missed_within_days), so only weekly can be affected; the others
    return None and their last_scheduled_date (biweekly's 14-day anchor)
    is left alone.
    """
    if recurrence_type != "weekly":
        return None
    hm = _parse_hhmm(schedule_time)
    if hm is None:
        return None
    sh, sm = hm
    for delta in range(0, SCHEDULE_CATCHUP_DAYS + 1):
        past = now - timedelta(days=delta)
        if past.strftime("%A").lower() != (schedule_day or "").lower():
            continue
        slot = past.replace(hour=sh, minute=sm, second=0, microsecond=0)
        if (now - slot).total_seconds() > SCHEDULE_CATCHUP_MINUTES * 60:
            return past.strftime("%Y-%m-%d")
    return None


async def _fire_scheduled_rollcalls():
    """Fire any one-shot scheduled rollcalls whose scheduled_at time has passed."""
    from rollcall_manager import manager
    from handlers.lifecycle import get_status_keyboard, record_panel, _build_panel_text

    pending = get_pending_scheduled_rollcalls()
    for row in pending:
        chat_id = row["chat_id"]
        title = row["title"]
        row_id = row["id"]
        try:
            rollcalls = manager.get_rollcalls(chat_id)
            if len(rollcalls) >= 3:
                logging.warning(
                    "[scheduler] Cannot fire scheduled rollcall '%s' for chat %s: 3 active rollcalls",
                    title, chat_id,
                )
                # Read before the template goes: the row's own title is the
                # template's NAME, internal for a one-off ("__once_…").
                from db import get_template as _get_template
                shown = (_get_template(chat_id, title) or {}).get("title") or title
                # Mark as fired anyway so it doesn't loop forever — and drop
                # the hidden __once_ template that existed only to carry this
                # one firing's fields. It was only deleted on the success
                # path, so a capped one-off orphaned it forever (and the idle
                # nudge could then offer "Start '__once_…' now").
                if mark_scheduled_rollcall_fired(row_id):
                    from services.templates import is_reserved_once_template_name
                    if is_reserved_once_template_name(title):
                        from db import delete_template as _delete_template
                        try:
                            _delete_template(chat_id, title)
                        except Exception:
                            logging.exception(
                                "[scheduler] Failed to delete one-off template %s for chat %s",
                                title, chat_id,
                            )
                try:
                    await bot.send_message(
                        chat_id,
                        f"⚠️ Could not auto-start '{shown}': maximum 3 active rollcalls already open.",
                    )
                except Exception:
                    pass
                continue

            # Claim this row before creating anything: if the process
            # crashes anywhere below (between creating the rollcall and the
            # old end-of-function mark_scheduled_rollcall_fired call), a
            # restart would previously re-fetch this same still-unfired row
            # and create a second rollcall for it. Claiming first means a
            # mid-fire crash instead skips the fire — recoverable by hand,
            # unlike a silent duplicate rollcall.
            #
            # The claim itself is a compare-and-swap (WHERE is_fired=FALSE) —
            # if it fails, another process already claimed this row between
            # our SELECT and this UPDATE, so back off instead of firing too.
            if not mark_scheduled_rollcall_fired(row_id):
                logging.info(
                    "[scheduler] Skipping scheduled rollcall id=%s for chat %s — "
                    "already claimed by another process.", row_id, chat_id,
                )
                continue

            # One-time "Schedule" (web unified flow) always saves a template
            # first, then repurposes this row's existing `title` column to
            # hold that template's NAME rather than a bare display title —
            # no new column needed. If one matches, start from it (full
            # fields: location/fee/cap/event-time) via the same
            # start_template every other template-start path already uses;
            # otherwise fall back to the original bare-title behavior
            # (covers rows created before this feature existed, or a
            # template that was deleted after the entry was scheduled).
            from db import get_template as _get_template
            tmpl = _get_template(chat_id, title)
            if tmpl:
                from services import templates as _tmpl_svc
                result = await _tmpl_svc.start_template(
                    chat_id=chat_id, name=title,
                    admin_user_id=row.get("created_by_uid") or 0,
                    admin_name=row.get("created_by_name") or "(scheduled)",
                )
                rc = manager.get_rollcall(chat_id, result["rc_index"])
                rc_index = result["rc_index"]
                # /schedule_once's default (no save_as_template): the template
                # existed only to carry fields through to this rollcall and was
                # never meant to be kept. Its reserved name says so; delete it
                # now that build_rollcall_from_template has already copied
                # everything onto rc. A real admin-named template (created via
                # /set_template, or /schedule_once ... save_as_template=name)
                # never matches the reserved prefix and is never touched here.
                if _tmpl_svc.is_reserved_once_template_name(title):
                    from db import delete_template as _delete_template
                    _delete_template(chat_id, title)
            else:
                rc = manager.add_rollcall(chat_id, title)
                rc.save()
                rc_index = len(manager.get_rollcalls(chat_id)) - 1
            rc_number = rc_index + 1

            try:
                markup = await get_status_keyboard(rc_number, chat_id)
                text = _build_panel_text(rc, rc_number)
                sent = await bot.send_message(chat_id, text, reply_markup=markup)
                record_panel(chat_id, rc_number, rc, sent.message_id, drawn=(text, markup))
            except Exception:
                logging.exception("[scheduler] Panel send failed for '%s' chat %s", title, chat_id)
                try:
                    await bot.send_message(
                        chat_id,
                        f"📋 *{_esc_md(title)}* rollcall is now open! Vote with /in or /out.",
                        parse_mode="Markdown",
                    )
                except Exception:
                    logging.exception("[scheduler] Fallback announce also failed for '%s'", title)

            from handlers.lifecycle import post_setup_note
            await post_setup_note(chat_id, rc_number)

            # Template path: services.templates.start_template already did
            # this. The bare-title fallback didn't go through a service.
            ensure_reminder_loop(chat_id, rc.timezone or None)

            logging.info("[scheduler] Fired scheduled rollcall '%s' for chat %s", title, chat_id)
        except Exception:
            logging.exception(
                "[scheduler] Failed to fire scheduled rollcall id=%s '%s' chat=%s",
                row_id, title, chat_id,
            )


async def check_template_schedules():
    """Persistent loop that fires scheduled templates at their configured day/time.

    Iterates roughly once per minute; the catch-up window in _is_due_now
    means we don't need micro-precise alignment, just regular polling.
    """
    # Align to the next minute boundary before entering the loop (purely
    # cosmetic for logs — the catch-up window means timing doesn't have to
    # be precise).
    current_sec = int(datetime.now().strftime("%S"))
    if current_sec != 0:
        await asyncio.sleep(60 - current_sec)

    global _last_group_name_refresh
    while True:
        # Liveness stamp, first thing in the tick. Read back on the next boot
        # to work out how long the bot was gone — the only record that
        # survives an outage that took the watchdog down with it.
        try:
            import uptime as _uptime
            _uptime.beat()
        except Exception:
            logging.exception("Error writing uptime heartbeat")

        # Hourly (self-throttled): does Telegram still intend to deliver the
        # update types we asked for? Catches the Sept 2026 dead-buttons cause
        # directly, rather than inferring it from a silence.
        try:
            from bot_state import check_update_delivery
            await check_update_delivery()
        except Exception:
            logging.exception("Error checking update delivery config")

        # Fire any one-shot web-scheduled rollcalls whose time has passed.
        try:
            await _fire_scheduled_rollcalls()
        except Exception:
            logging.exception("Error in _fire_scheduled_rollcalls")

        # Daily group-name refresh — group titles change rarely, so a once-a-day
        # sweep is enough. Piggybacks on this persistent loop's minute tick.
        try:
            today_utc = datetime.utcnow().strftime("%Y-%m-%d")
            if _last_group_name_refresh != today_utc:
                _last_group_name_refresh = today_utc
                # In the background: it paces itself (0.2 s a chat), and
                # scheduled rollcalls in this same loop must not wait for it.
                _spawn(_refresh_all_group_names())
        except Exception:
            logging.exception("Error in daily group-name refresh")

        # Weekly dues nudges, monthly digest cards, idle re-engagement.
        # Stamps persist in system_config, so restarts never re-fire.
        try:
            from periodic_jobs import run_periodic_jobs
            await run_periodic_jobs()
        except Exception:
            logging.exception("Error in periodic jobs tick")

        try:
            scheduled = get_all_scheduled_templates()
            for tmpl in scheduled:
                chat_id = tmpl.get("chatid")
                schedule_day = tmpl.get("schedule_day")
                schedule_time = tmpl.get("schedule_time")
                last_date = tmpl.get("last_scheduled_date")
                recurrence_type = tmpl.get("recurrence_type", "weekly") or "weekly"

                if not chat_id or not schedule_time:
                    continue
                if recurrence_type != "daily" and not schedule_day:
                    continue

                try:
                    from rollcall_manager import manager
                    chat = manager.get_chat(chat_id)
                    tz = pytz.timezone(chat.get("timezone", "Asia/Kolkata"))
                except Exception:
                    tz = pytz.timezone("Asia/Kolkata")

                now = datetime.now(tz)
                today_date = now.strftime("%Y-%m-%d")

                # Auto-disable a schedule once it's past its expiry — the
                # template and its content are untouched, only the recurring
                # schedule turns off (same as an admin toggling it off), so a
                # schedule can never be silently left running for years past
                # when it was set up. See services.templates.set_schedule.
                expires_at = tmpl.get("schedule_expires_at")
                if expires_at:
                    try:
                        if now.date() > datetime.strptime(expires_at, "%Y-%m-%d").date():
                            from services.templates import disable_schedule as _disable_schedule
                            try:
                                _disable_schedule(chat_id, tmpl["name"], 0, "(scheduler — expired)")
                                logging.info(
                                    f"[scheduler] Auto-disabled expired schedule '{tmpl.get('name')}' "
                                    f"for chat {chat_id} (expired {expires_at})"
                                )
                            except Exception:
                                logging.exception(
                                    f"Failed to auto-disable expired schedule '{tmpl.get('name')}' for chat {chat_id}"
                                )
                            continue
                    except ValueError:
                        pass

                try:
                    due = _is_due_now(schedule_time, schedule_day, last_date, now, recurrence_type)
                    if not due and recurrence_type == "weekly":
                        due = _missed_within_days(
                            schedule_day, schedule_time, last_date, now, SCHEDULE_CATCHUP_DAYS
                        )
                except Exception:
                    # A single malformed template row must not abort this
                    # tick's processing of every other template — skip just
                    # this one and retry on the next tick.
                    logging.exception(
                        f"[scheduler] due-check failed for template '{tmpl.get('name')}' "
                        f"chat {chat_id} — skipping this tick"
                    )
                    continue
                if not due:
                    continue

                try:
                    started = await _auto_start_from_template(chat_id, tmpl, stamp_date=today_date)
                    if started:
                        logging.info(
                            f"[scheduler] Auto-started template '{tmpl.get('name')}' for chat {chat_id} "
                            f"(scheduled {schedule_day} {schedule_time}, fired at {now.strftime('%H:%M:%S')})"
                        )
                    else:
                        logging.info(
                            f"[scheduler] Skipped auto-start for template '{tmpl.get('name')}' "
                            f"chat {chat_id} (e.g. rollcall cap) — not stamped, will retry next tick"
                        )
                except Exception:
                    logging.exception(
                        f"Failed to auto-start template '{tmpl.get('name')}' for chat {chat_id}"
                    )

        except Exception:
            logging.exception("Error in template schedule loop")

        await asyncio.sleep(60)