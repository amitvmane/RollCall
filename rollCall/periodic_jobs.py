"""
Periodic background jobs — weekly dues nudges, monthly digest cards, and
idle-group re-engagement.

Driven by the minute tick in check_reminders.check_template_schedules().
Every job's run-once stamp lives in system_config (persistent), so a bot
restart can never re-fire a DM or group post that already went out.

Firing rules (all in each chat's own timezone):
  weekly dues nudge   — Sunday >= 18:00, once per ISO week, opt-in via
                        /dues_nudges on (chats.dues_weekly_nudge)
  monthly digest      — 1st of month >= 09:00, once per month:
                        season wrap-up card (respects shh) + dues statement
                        (money post — always sends, per the ledger rule)
  idle re-engagement  — daily sweep; groups with templates but no rollcall
                        in 14 days get ONE admin DM, re-armed after 30 days
  ghost auto-forgive  — daily sweep; sessions nobody ever marked up get
                        treated as "everyone attended" after a grace window
"""
import asyncio
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import pytz

from bot_state import bot, _log_task_exc
import money as _money

IDLE_DAYS = 14
IDLE_RENUDGE_DAYS = 30

# Ghost auto-forgive: how long an ended session may sit unmarked before we
# treat it as "everyone who was IN showed up". 0 disables the sweep.
#
# Why this exists: ghost counts are only ever INCREMENTED by an admin
# explicitly marking no-shows, but they are only ever DECREMENTED by that
# same admin answering the post-/erc "any ghosts?" prompt. Punishment is
# therefore automatic while forgiveness needs a button tap after every single
# game — an asymmetry that guarantees drift. Someone who ghosted once and has
# attended ever since stays flagged forever, and gets a reconfirmation prompt
# on every /in, purely because nobody tapped the prompt.
#
# This sweep can only ever forgive: a session that was never marked never
# added a ghost to anyone, so processing it as "all attended" strictly
# decrements. There is no input that makes it punish someone.
GHOST_AUTOFORGIVE_DAYS = int(os.environ.get("GHOST_AUTOFORGIVE_DAYS", "7"))

# Outer bound for the lookback, matching the /mark_absent panel's own window —
# keeps a first run after upgrade from churning through ancient history.
_AUTOFORGIVE_MAX_LOOKBACK_DAYS = 30


def _tz_for(chat_id: int):
    try:
        from rollcall_manager import manager
        return pytz.timezone(manager.get_chat(chat_id).get("timezone", "Asia/Kolkata"))
    except Exception:
        return pytz.timezone("Asia/Kolkata")


def _utc_str(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


_vote_log_pruned_on = None   # UTC date of the last successful vote-log prune
_vote_log_retry_at = 0.0     # monotonic: no attempt before this (boot delay / backoff)
VOTE_LOG_BOOT_DELAY = 15 * 60
VOTE_LOG_RETRY = 60 * 60


def _prune_vote_log_daily() -> None:
    """Activity-log vote rows older than 90 days, once a day: on the first
    tick of each UTC day. It used to need the tick to land in exactly 03:05
    UTC, so a missed minute skipped the day. Not in the first minutes after a
    boot (a restart shouldn't add a DELETE to its busiest tick); a failure is
    retried an hour later, and the day counts as done only once it worked.
    Stays on the event loop: the SQLite connection is main-thread only."""
    global _vote_log_pruned_on, _vote_log_retry_at
    today = datetime.now(timezone.utc).date()
    if _vote_log_pruned_on == today:
        return
    now = time.monotonic()
    if not _vote_log_retry_at:
        _vote_log_retry_at = now + VOTE_LOG_BOOT_DELAY
    if now < _vote_log_retry_at:
        return
    try:
        import db as _db_vl
        _db_vl.prune_vote_log()
        _vote_log_pruned_on = today
    except Exception:
        _vote_log_retry_at = now + VOTE_LOG_RETRY
        logging.exception("[periodic] vote log prune failed — retrying in an hour")


async def run_periodic_jobs() -> None:
    """One tick — cheap when nothing is due. Called every minute."""
    try:
        await _weekly_dues_nudges()
    except Exception:
        logging.exception("[periodic] weekly dues nudge sweep failed")
    try:
        await _weekly_dues_report()
    except Exception:
        logging.exception("[periodic] weekly dues report sweep failed")
    try:
        from services import dues_record
        await dues_record.tick()
        await dues_record.post_weekly()         # after the reminders, which carry it
        await dues_record.mail_weekly()
    except Exception:
        logging.exception("[periodic] dues record sweep failed")
    try:
        await _monthly_digests()
    except Exception:
        logging.exception("[periodic] monthly digest sweep failed")
    try:
        await _review_merge_nudges()
    except Exception:
        logging.exception("[periodic] review merge nudge sweep failed")
    try:
        await _idle_reengagement()
    except Exception:
        logging.exception("[periodic] idle re-engagement sweep failed")
    try:
        await _ghost_auto_forgive()
    except Exception:
        logging.exception("[periodic] ghost auto-forgive sweep failed")
    try:
        await _vote_digests()
    except Exception:
        logging.exception("[periodic] vote digest sweep failed")
    try:
        await asyncio.wait_for(_weather_alerts(), timeout=_WEATHER_TICK_BUDGET)
    except asyncio.TimeoutError:
        logging.warning("[periodic] weather alert lookup took over %ss — skipped this tick",
                        _WEATHER_TICK_BUDGET)
    except Exception:
        logging.exception("[periodic] weather alert sweep failed")
    try:
        _prune_expired_config()
    except Exception:
        logging.exception("[periodic] system_config prune failed")
    try:
        from services import traffic as _traffic
        _traffic.flush()
    except Exception:
        logging.exception("[periodic] traffic counter flush failed")
    # Partner webhooks: retries that are due (first attempts go out at once),
    # capped like the weather step so a slow receiver can't hold the tick.
    try:
        from services import webhooks as _wh
        await asyncio.wait_for(_wh.deliver_due(), timeout=_WEATHER_TICK_BUDGET)
    except asyncio.TimeoutError:
        logging.warning("[periodic] webhook deliveries took over %ss — rest next tick", _WEATHER_TICK_BUDGET)
    except Exception:
        logging.exception("[periodic] webhook deliveries failed")
    # Notification emails for people without Telegram (services/email_notify).
    try:
        from services import email_notify as _en
        # Its own time budget, not wait_for: cancelling mid-send would leave a
        # sent email marked pending, and it would go out twice.
        await _en.deliver_due(budget_seconds=_WEATHER_TICK_BUDGET)
        if datetime.now(timezone.utc).minute == 0:
            _en.prune()
    except Exception:
        logging.exception("[periodic] notification emails failed")
    try:
        from services import api_usage as _au
        _au.flush()
    except Exception:
        logging.exception("[periodic] API usage flush failed")
    try:
        from services import app_usage as _apu
        _apu.flush()
        if datetime.now(timezone.utc).hour == 3 and datetime.now(timezone.utc).minute == 0:
            _apu.prune()
    except Exception:
        logging.exception("[periodic] app usage flush failed")
    _prune_vote_log_daily()
    if datetime.now(timezone.utc).minute == 0:
        try:
            from api import partner_gateway as _pg
            _pg.prune()
        except Exception:
            logging.exception("[periodic] idempotency prune failed")
        try:
            from services import api_usage as _au
            _au.prune()
        except Exception:
            logging.exception("[periodic] API usage prune failed")
    # App keys close to expiring: warn the issuer and owners (14 and 3 days
    # out, once each). Once a day, from the first tick after 03:30 UTC
    # (09:00 IST) — stamped, so a missed minute doesn't skip the day.
    try:
        await asyncio.wait_for(_key_expiry_daily(), timeout=_WEATHER_TICK_BUDGET)
    except asyncio.TimeoutError:
        logging.warning("[periodic] key-expiry notices took over %ss", _WEATHER_TICK_BUDGET)
    except Exception:
        logging.exception("[periodic] key-expiry notices failed")


async def _key_expiry_daily() -> None:
    import db as _db
    now_utc = datetime.now(timezone.utc)
    if (now_utc.hour, now_utc.minute) < (3, 30):
        return
    today = now_utc.strftime("%Y-%m-%d")
    if _db.get_system_config("key_expiry_last") == today:
        return
    _db.set_system_config("key_expiry_last", today)
    from services import partner_api as _pa
    await _pa.notify_expiring()


# ── Bundled vote notices ──────────────────────────────────────────────────────

async def _vote_digests() -> None:
    """Post each bundled group's summary when its interval is up — and only
    if something on the list moved. services.vote_digest decides; this
    only delivers, outside any chat lock (the send may be paced)."""
    import db as _db
    from services.vote_digest import due_digest

    for chat_id in _db.get_chat_ids_with_vote_digest():
        try:
            text = due_digest(chat_id)
            if text:
                await bot.send_message(chat_id, text)
        except Exception:
            logging.exception("[periodic] vote digest failed for chat %s", chat_id)


# ── Weather alerts ────────────────────────────────────────────────────────────

# Two looks per game: the evening-before window and a final check shortly
# before. The early one posts only when rain is expected; the late one also
# posts "now looks clear" if the early one had warned — otherwise a group
# warned the night before would never hear the all-clear.
_WEATHER_EARLY_HOURS = 18
_WEATHER_LATE_HOURS = 3

# This runs in the minute tick that also fires scheduled rollcalls, and a
# forecast lookup is outbound HTTP. So each tick looks up at most ONE game
# (any other game due is picked up on the next tick, a minute later), and
# the whole step is capped — a hanging weather service costs one tick at
# most this long, never the schedule. The game is stamped before the lookup,
# so a capped lookup is not retried every minute.
_WEATHER_TICK_BUDGET = 20


async def _weather_alerts() -> None:
    import db as _db
    from services import weather as weather_svc
    from rollcall_manager import manager

    now = datetime.now(timezone.utc)
    for chat_id in _db.get_chat_ids_with_weather_alerts():
        for rc in manager.get_rollcalls(chat_id):
            try:
                when = weather_svc.game_time(rc)
                if when is None or not rc.location or rc.id is None:
                    continue
                hours_left = (when - now).total_seconds() / 3600
                if hours_left <= 0:
                    continue
                if hours_left <= _WEATHER_LATE_HOURS:
                    stage = "late"
                elif hours_left <= _WEATHER_EARLY_HOURS:
                    stage = "early"
                else:
                    continue
                stamp = f"weather_{stage}:{rc.id}"
                if _db.get_system_config(stamp):
                    continue
                # Stamp first: a forecast service that keeps failing must not
                # be retried (and logged) every minute until the game.
                _db.set_system_config(stamp, now.isoformat(timespec="seconds"))
                result = await weather_svc.rollcall_weather(rc)
                if result["ok"]:
                    weather_svc.remember(rc.id, result["text"])
                    warned_early = bool(_db.get_system_config(f"weather_warned:{rc.id}"))
                    rainy = result["result"]["rainy"] > 0
                    if rainy or (stage == "late" and warned_early):
                        if rainy:
                            _db.set_system_config(f"weather_warned:{rc.id}", "1")
                        await bot.send_message(chat_id, "🌦 " + result["text"])
            except Exception:
                logging.exception("[periodic] weather alert failed for chat %s rollcall %s",
                                  chat_id, getattr(rc, "id", None))
            else:
                return  # reached only after a lookup: one per tick (_WEATHER_TICK_BUDGET)


# ── system_config housekeeping ────────────────────────────────────────────────

# Per-rollcall weather stamps/forecasts and per-place geocoder results are
# written to system_config and nothing else ever removes them — one set per
# game, for the life of the deployment. All are useless well before this
# age: forecasts only cover games ≤6 days out and the geocoder cache's own
# TTL is 7 days. (Run-once stamps for jobs are keyed per chat, not per game,
# so they are bounded and stay.)
_EXPIRING_CONFIG_PREFIXES = ("weather_early:", "weather_late:", "weather_warned:",
                             "weather_last:", "geo:")
_EXPIRING_CONFIG_DAYS = 8


def _prune_expired_config() -> None:
    import db as _db
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _db.get_system_config("config_prune_last") == today:
        return
    _db.set_system_config("config_prune_last", today)
    cutoff = _utc_str(datetime.now(timezone.utc) - timedelta(days=_EXPIRING_CONFIG_DAYS))
    removed = _db.delete_system_config_before(_EXPIRING_CONFIG_PREFIXES, cutoff)
    # Who was added to a game after it ended (services/players): a year is
    # long past any settling or reversing.
    _db.delete_system_config_before(("played:",), _utc_str(datetime.now(timezone.utc) - timedelta(days=400)))
    try:
        from services import webhooks as _wh
        _wh.prune()
    except Exception:
        logging.exception("[periodic] webhook outbox prune failed")
    try:
        from services import traffic as _traffic
        _traffic.prune()
    except Exception:
        logging.exception("[periodic] api_hits prune failed")
    try:
        from services import buzz_mute as _bm
        _bm.prune()
    except Exception:
        logging.exception("[periodic] buzz_log prune failed")
    if removed:
        logging.info("[periodic] pruned %d expired system_config rows", removed)


# ── Weekly dues nudges ────────────────────────────────────────────────────────

async def _weekly_dues_nudges() -> None:
    import db as _db

    for chat_id in _db.get_all_chat_ids_with_dues():
        tz = _tz_for(chat_id)
        now = datetime.now(tz)
        if now.weekday() != 6 or now.hour < 18:  # Sunday evening
            continue
        week = now.strftime("%G-W%V")
        stamp_key = f"dues_nudge:{chat_id}"
        if _db.get_system_config(stamp_key) == week:
            continue
        _db.set_system_config(stamp_key, week)

        try:
            # One post that tags everyone who owes; silent when nobody does.
            from handlers.dues import send_dues_reminder
            if (await send_dues_reminder(chat_id, weekly=True))["sent"]:
                logging.info(f"[periodic] weekly dues nudge sent for chat {chat_id}")
        except Exception:
            logging.exception(f"[periodic] weekly dues nudge failed for chat {chat_id}")


# ── Weekly dues report ────────────────────────────────────────────────────────

async def _weekly_dues_report() -> None:
    import db as _db

    for chat_id in _db.get_all_chat_ids_with_dues_report():
        tz = _tz_for(chat_id)
        now = datetime.now(tz)
        if now.weekday() != 6 or now.hour < 20:  # Sunday >= 20:00 local
            continue
        week = now.strftime("%G-W%V")
        stamp_key = f"dues_report:{chat_id}"
        if _db.get_system_config(stamp_key) == week:
            continue
        _db.set_system_config(stamp_key, week)

        try:
            from services import dues as dues_svc
            from bot_state import send_md_fallback
            snapshot = dues_svc.dues_snapshot(chat_id)
            text = "📋 *Weekly dues snapshot*\n\n" + snapshot["text"]
            await send_md_fallback(chat_id, text, disable_notification=True)      # the 6 pm reminder already pinged
            logging.info(f"[periodic] weekly dues report sent for chat {chat_id}")
        except Exception:
            logging.exception(f"[periodic] weekly dues report failed for chat {chat_id}")


# ── Monthly digests ───────────────────────────────────────────────────────────

def _prev_month_window(now_local: datetime):
    """Return (start_utc_str, end_utc_str, label) for the previous calendar month."""
    first_this = now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_prev = first_this - timedelta(days=1)
    first_prev = last_prev.replace(day=1)
    label = first_prev.strftime("%B %Y")
    return _utc_str(first_prev), _utc_str(first_this), label


async def _monthly_digests() -> None:
    """On the 1st (from 09:00 local; caught up until the 3rd if the bot was
    down): last month's wrap-up card, then — in January — the yearly review,
    then the treasury statement. Each is stamped before sending, so a
    restart never posts one twice."""
    import db as _db
    from services import review as review_svc

    since = (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%d %H:%M:%S")
    for chat_id in _db.get_active_group_chat_ids(since):
        tz = _tz_for(chat_id)
        now = datetime.now(tz)
        if now.day > 3 or (now.day == 1 and now.hour < 9):
            continue
        month = now.strftime("%Y-%m")
        stamp_key = f"monthly_digest:{chat_id}"
        # The yearly review has its own stamp: a restart after the card was
        # stamped but before the review posted must still post the review
        # (checking only this stamp skipped it for good).
        month_done = _db.get_system_config(stamp_key) == month
        if month_done and now.month != 1:
            continue
        if not month_done:
            _db.set_system_config(stamp_key, month)

        start_s, end_s, label = _prev_month_window(now)
        last = now.date().replace(day=1) - timedelta(days=1)
        from rollcall_manager import manager
        quiet = manager.get_shh_mode(chat_id)
        group_name = (_db.get_or_create_chat(chat_id) or {}).get("group_name") or "Our Group"

        # Season wrap-up card — celebratory, respects shh mode. Counted by
        # services/review (each game once per person, merged names folded,
        # games filed by the day they were played).
        try:
            if not quiet and not month_done:
                r = review_svc.month_review(chat_id, last.year, last.month, now=now.date())
                if r["game_count"] >= 2:
                    from utils.card_gen import month_wrapup_card
                    buf = month_wrapup_card(
                        group_name, label, r["game_count"], r["avg_players"],
                        # Mark guests. A one-off name in the members list reads
                        # like a stranger crept into the stats; saying "guest"
                        # is both honest and how the group already thinks of
                        # someone added with /sif.
                        [{"name": p["name"] + (" (guest)" if p["kind"] == "proxy" else ""),
                          "attended": p["played"]} for p in r["people"] if p["played"]][:5],
                    )
                    since_note = (f" (games on record from {r['start'].day} {r['start'].strftime('%b')})"
                                  if r["from_record"] else "")
                    await bot.send_photo(
                        chat_id, buf,
                        caption=f"🏆 {label} wrap-up — {r['game_count']} games, "
                                f"{r['avg_players']:g} players per game on average{since_note}. Share it!",
                    )
        except Exception:
            logging.exception(f"[periodic] wrap-up card failed for chat {chat_id}")

        # The yearly review — January only, after last month's card.
        if now.month == 1:
            await _yearly_review(chat_id, now.year - 1, now.date(), group_name, quiet)

        # Dues statement — money post, always sends (ledger durability rule).
        try:
            chat_row = _db.get_or_create_chat(chat_id)
            if chat_row.get("dues_enabled") and not month_done:
                txns = _db.get_fund_transactions_between(chat_id, start_s, end_s)
                if txns:
                    inflow = sum(t["amount"] for t in txns if t["amount"] > 0)
                    outflow = sum(-t["amount"] for t in txns if t["amount"] < 0)
                    balance = _db.get_fund_balance(chat_id)
                    await bot.send_message(
                        chat_id,
                        f"🏦 Treasury statement — {label}\n\n"
                        f"⬆️ In: {_money.fmt(chat_id, inflow)}\n"
                        f"⬇️ Out: {_money.fmt(chat_id, outflow)}\n"
                        f"💰 Fund balance: {_money.fmt(chat_id, balance)}\n\n"
                        f"Full history: /fund_history",
                    )
        except Exception:
            logging.exception(f"[periodic] dues statement failed for chat {chat_id}")


async def _yearly_review(chat_id: int, year: int, today, group_name: str, quiet: bool) -> None:
    """The year in review (services/review), posted once per group per year.
    Celebratory, so shh mode skips it, like the monthly card."""
    import db as _db
    from services import review as review_svc
    stamp_key = f"yearly_review:{chat_id}"
    if quiet or _db.get_system_config(stamp_key) == str(year):
        return
    try:
        r = review_svc.year_review(chat_id, year, now=today)
        body = review_svc.text(r, group_name) if r["game_count"] >= 2 else None
        # Stamped either way: a year with nothing to post is settled too
        # (the January runs would otherwise recount it every tick).
        _db.set_system_config(stamp_key, str(year))
        if body is None:
            return
        from bot_state import send_long
        await send_long(chat_id, body)
        logging.info(f"[periodic] {year} review posted for chat {chat_id}")
    except Exception:
        logging.exception(f"[periodic] yearly review failed for chat {chat_id}")


async def _review_merge_nudges() -> None:
    """From 20 Dec (10:00 local), once a year per group: if guest names
    still look like someone already in the group, say so before the 1 Jan
    review — until an admin merges them (or marks them a different person),
    the review counts them as two people. Silent when nothing is pending and
    in shh mode (no review is posted there either)."""
    import db as _db
    since = (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%d %H:%M:%S")
    for chat_id in _db.get_active_group_chat_ids(since):
        now = datetime.now(_tz_for(chat_id))
        if now.month != 12 or now.day < 20 or (now.day == 20 and now.hour < 10):
            continue
        stamp_key = f"review_merge_nudge:{chat_id}"
        if _db.get_system_config(stamp_key) == str(now.year):
            continue
        _db.set_system_config(stamp_key, str(now.year))
        try:
            from rollcall_manager import manager
            if manager.get_shh_mode(chat_id):
                continue
            from services.identity import review_queue
            pending = review_queue(chat_id)["pending"]
            if not pending:
                continue
            shown = ", ".join(pending[:8]) + (f" and {len(pending) - 8} more" if len(pending) > 8 else "")
            await bot.send_message(
                chat_id,
                f"🧹 The {now.year} review posts here on 1 Jan.\n\n"
                f"{len(pending)} guest name(s) look like someone already in the group: {shown}.\n"
                "Until they are merged, the review counts them as separate people.\n\n"
                "Admins: on the group's web page, Admin → Merge identities "
                "(merge, or mark as a different person). Preview anytime: /stats year",
            )
        except Exception:
            logging.exception(f"[periodic] review merge nudge failed for chat {chat_id}")


# ── Idle-group re-engagement ──────────────────────────────────────────────────

def _parse_ended_at(value):
    """ended_at is a datetime on Postgres and an ISO-ish string on SQLite."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip().replace("Z", "+00:00").replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def _ghost_auto_forgive() -> None:
    """Treat long-unmarked sessions as 'everyone attended' and forgive.

    See GHOST_AUTOFORGIVE_DAYS above for why. Strictly decrements — an
    unmarked session never added a ghost to anyone in the first place.
    """
    if GHOST_AUTOFORGIVE_DAYS <= 0:
        return

    import db as _db
    from handlers.ghost import _decrement_attended

    # Once per day for the whole sweep, same persistent-stamp pattern as the
    # idle sweep so a restart can't make it run repeatedly.
    today = datetime.now(pytz.timezone("Asia/Kolkata")).strftime("%Y-%m-%d")
    if _db.get_system_config("ghost_autoforgive_last") == today:
        return
    _db.set_system_config("ghost_autoforgive_last", today)

    cutoff = datetime.now(timezone.utc) - timedelta(days=GHOST_AUTOFORGIVE_DAYS)
    swept = 0

    for chat_id in _db.get_all_chat_ids():
        try:
            # Ghost tracking off → the whole concept doesn't apply here.
            if not _db.get_or_create_chat(chat_id).get("ghost_tracking_enabled"):
                continue

            stale = [
                rc for rc in _db.get_unprocessed_rollcalls(
                    chat_id, days=_AUTOFORGIVE_MAX_LOOKBACK_DAYS)
                if (ended := _parse_ended_at(rc.get("ended_at"))) and ended <= cutoff
            ]
            for rc in stale:
                rc_id = rc["id"]
                in_users = _db.get_rollcall_in_users(rc_id)
                # selected=set() == "nobody ghosted", the same call the
                # "✅ No, all showed up" button makes.
                _decrement_attended(chat_id, rc_id, in_users, set())
                _db.mark_rollcall_absent_done(rc_id)
                swept += 1
                logging.info(
                    "[periodic] ghost auto-forgive: chat=%s rollcall=%s (%r) "
                    "unmarked for >%sd — forgave %d attendee(s)",
                    chat_id, rc_id, rc.get("title"), GHOST_AUTOFORGIVE_DAYS,
                    len(in_users),
                )
        except Exception:
            logging.exception("[periodic] ghost auto-forgive failed for chat %s", chat_id)

    if swept:
        logging.info("[periodic] ghost auto-forgive: processed %d stale session(s)", swept)


async def _idle_reengagement() -> None:
    import db as _db

    # Once per day (IST anchor) for the whole sweep.
    today = datetime.now(pytz.timezone("Asia/Kolkata")).strftime("%Y-%m-%d")
    if _db.get_system_config("idle_check_last") == today:
        return
    _db.set_system_config("idle_check_last", today)

    cutoff = (datetime.now(timezone.utc) - timedelta(days=IDLE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    # Bot-wide, unscoped-by-design join — offloaded off the event loop so this
    # once-a-day scheduler sweep doesn't stall Telegram polling/REST for its
    # whole duration. Applies to BOTH backends: this used to be SQLite-only
    # because psycopg2's SimpleConnectionPool isn't thread-safe, which left
    # Postgres deployments blocking the loop here. db.py now uses
    # ThreadedConnectionPool, so both take the same path.
    idle_chats = await asyncio.get_running_loop().run_in_executor(
        _db._stats_executor, _db.get_idle_chats, cutoff
    )

    for row in idle_chats:
        chat_id = row["chat_id"]
        try:
            last_nudge = row.get("last_idle_nudge")
            if last_nudge:
                try:
                    nudged_at = datetime.fromisoformat(str(last_nudge).replace("Z", "+00:00"))
                    if nudged_at.tzinfo is None:
                        nudged_at = nudged_at.replace(tzinfo=timezone.utc)
                    if datetime.now(timezone.utc) - nudged_at < timedelta(days=IDLE_RENUDGE_DAYS):
                        continue
                except (ValueError, TypeError):
                    pass

            actor = _db.get_last_admin_actor(chat_id)
            if not actor or not actor.get("admin_id"):
                continue
            # Never offer a hidden one-off (__once_…) template: it isn't the
            # group's, and starting it would hand out an internal name.
            from services.templates import is_reserved_once_template_name
            templates = [t for t in _db.get_templates(chat_id)
                         if not is_reserved_once_template_name(t.get("name"))]
            if not templates:
                continue
            tmpl_name = templates[0].get("name") or "template"
            group_name = row.get("group_name") or "your group"

            from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
            markup = InlineKeyboardMarkup()
            markup.add(InlineKeyboardButton(
                f"▶️ Start '{tmpl_name}' now",
                callback_data=f"idle_start_{chat_id}_{actor['admin_id']}",
            ))

            # Stamp BEFORE the DM attempt: an unreachable admin (never started
            # the bot) must not cause a failed-DM retry every single day.
            _db.update_chat_settings(chat_id, last_idle_nudge=now_iso)

            await bot.send_message(
                actor["admin_id"],
                f"👋 {group_name} hasn't had a game in {IDLE_DAYS}+ days.\n"
                f"Want to get one going? One tap starts a rollcall from your "
                f"'{tmpl_name}' template.",
                reply_markup=markup,
            )
            logging.info(f"[periodic] idle nudge DM sent for chat {chat_id}")
        except Exception:
            logging.exception(f"[periodic] idle nudge failed for chat {chat_id}")
