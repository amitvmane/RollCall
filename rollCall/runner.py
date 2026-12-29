"""
RollCall Bot Runner
Main entry point with health monitoring, validation, and graceful shutdown
"""

import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone

from db import init_db, db_ping, db_type
from backup_status import audit_status, backup_freshness, remote_sync_freshness
from aiohttp import web


class JsonFormatter(logging.Formatter):
    """One-line JSON log records — machine-readable for log aggregators."""

    def format(self, record):
        payload = {
            # Build a naive UTC datetime via fromtimestamp(timezone.utc) +
            # tz-strip — gives the exact same "YYYY-MM-DDTHH:MM:SS.fff" output
            # the old utcfromtimestamp(record.created) produced, but without
            # the Python 3.12 DeprecationWarning. The trailing "Z" is appended
            # explicitly so the JSON shape is byte-identical to the previous
            # log-aggregator-facing format.
            "ts": datetime.fromtimestamp(record.created, timezone.utc).replace(tzinfo=None).isoformat(timespec="milliseconds") + "Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        # Surface any structured extras attached via logger.info(..., extra={...}).
        for k, v in record.__dict__.items():
            if k in payload or k.startswith("_") or k in (
                "args", "asctime", "created", "exc_info", "exc_text", "filename",
                "funcName", "levelname", "levelno", "lineno", "module", "msecs",
                "message", "msg", "name", "pathname", "process", "processName",
                "relativeCreated", "stack_info", "thread", "threadName",
            ):
                continue
            try:
                json.dumps(v)
                payload[k] = v
            except (TypeError, ValueError):
                payload[k] = repr(v)
        return json.dumps(payload, ensure_ascii=False)


def _setup_logging():
    """Configure root logging. JSON when STRUCTURED_LOGS=true (or 1/yes),
    plain text otherwise. Writes to stdout and a daily rotating log file
    (/app/logs/bot.log, rotated at midnight, 5 days retained, 5 MB max)."""
    log_dir = "/app/logs"
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        log_dir = None  # Local dev / tests run outside the container

    structured = os.getenv("STRUCTURED_LOGS", "").strip().lower() in ("1", "true", "yes", "on")
    text_fmt = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    fmt = JsonFormatter() if structured else logging.Formatter(text_fmt)

    handlers: list[logging.Handler] = []
    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    handlers.append(stream)

    if log_dir:
        # Daily rotation at midnight UTC, keep 5 days of history.
        # RotatingFileHandler caps each file at 5 MB with 5 backups (total ≤30 MB).
        # We use size-based rotation as a practical cap; TimedRotatingFileHandler
        # doesn't support maxBytes so we pair both independently.
        # An unwritable log file (bind-mount permission drift on the host) must
        # never kill the bot — docker captures stdout regardless, so fall back
        # to console-only logging and say so loudly.
        from logging.handlers import RotatingFileHandler
        try:
            fh = RotatingFileHandler(
                f"{log_dir}/bot.log",
                maxBytes=5 * 1024 * 1024,
                backupCount=5,
                encoding="utf-8",
            )
            fh.setFormatter(fmt)
            handlers.append(fh)
        except OSError as e:
            print(
                f"WARNING: cannot open {log_dir}/bot.log ({e}) — "
                "file logging disabled, using stdout only. "
                "Fix host permissions on the ./logs bind mount.",
                flush=True,
            )

    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True)
    # Refusals of web-only ids are by design, not failures (chat_outbox).
    import chat_outbox
    chat_outbox.install_log_filter()
    logging.getLogger("TeleBot").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)


def _setup_error_sink():
    """Initialize Sentry if SENTRY_DSN is set and sentry-sdk is installed.
    Both are optional — the bot runs fine without either."""
    dsn = os.getenv("SENTRY_DSN", "").strip()
    if not dsn:
        return None
    try:
        import sentry_sdk
        from sentry_sdk.integrations.logging import LoggingIntegration
        sentry_sdk.init(
            dsn=dsn,
            traces_sample_rate=float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.0")),
            release=os.getenv("RELEASE_VERSION") or None,
            environment=os.getenv("ENVIRONMENT", "production"),
            integrations=[LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)],
        )
        return "ok"
    except ImportError:
        return "sentry-sdk not installed"
    except Exception as e:
        return f"sentry init failed: {e}"


_setup_logging()
_sentry_status = _setup_error_sink()

logger = logging.getLogger(__name__)
if _sentry_status == "ok":
    logger.info("✅ Sentry error reporting enabled")
elif _sentry_status:
    logger.warning(f"⚠️  Sentry not enabled: {_sentry_status}")

# Import bot components
try:
    from config import TELEGRAM_TOKEN, DATABASE_URL, ADMINS, WEBHOOK_URL, WEBHOOK_SECRET_TOKEN, MEMORY_MODE
    from telegram_helper import bot
    from rollcall_manager import manager
    from check_reminders import check_template_schedules, resume_reminder_loops
    from bot_state import _log_task_exc
except ImportError as e:
    logger.error(f"Failed to import required modules: {e}")
    sys.exit(1)

# Recreate the aiohttp session every 5 minutes so silently-dead TCP connections
# (dropped by NAT/firewall without RST) can't keep the bot frozen indefinitely.
try:
    import telebot.asyncio_helper as _asyncio_helper
    _asyncio_helper.SESSION_TIME_TO_LIVE = 300
    # Retries a dropped CONNECTION only. Telegram's 429 "Too Many Requests"
    # is raised straight to the caller in the async helper — nothing here
    # waits and retries it. A burst of votes therefore can lose a reply or a
    # panel edit (never the vote: that is saved first, see handlers/voting).
    _asyncio_helper.RETRY_ON_ERROR = True
    logger.info("aiohttp session TTL set to 300s, connection retry enabled")
except Exception:
    pass


def validate_environment():
    """Validate required environment variables"""
    logger.info("Validating environment configuration...")
    
    # Check Telegram token
    if not TELEGRAM_TOKEN or TELEGRAM_TOKEN == "YOUR_TOKEN_HERE":
        logger.error("❌ TELEGRAM_TOKEN not set in environment!")
        logger.error("Please set TELEGRAM_TOKEN (or API_KEY) in your .env file")
        sys.exit(1)
    
    logger.info("✅ TELEGRAM_TOKEN configured")
    
    # Check database URL
    if MEMORY_MODE:
        logger.warning("⚠️  MEMORY_MODE enabled — all data is in RAM and will be lost on restart")
        logger.warning("   Rollcalls, votes, templates, stats and tokens are NOT persisted.")
    elif not DATABASE_URL:
        logger.warning("⚠️  DATABASE_URL not set, using default SQLite")
        logger.warning("Database will be created at: /app/data/rollcall.db")
    else:
        from version_info import redact_dsn
        logger.info(f"✅ DATABASE_URL configured: {redact_dsn(DATABASE_URL.split('?')[0])}")
    
    # Check admin list
    if not ADMINS or len(ADMINS) == 0:
        logger.warning("⚠️  No ADMINS configured - broadcast feature will be disabled")
    else:
        logger.info(f"✅ {len(ADMINS)} admin(s) configured")
    
    # Verify required directories exist
    for directory in ['/app/data', '/app/logs']:
        if os.path.exists(directory):
            logger.info(f"✅ Directory exists: {directory}/")
        else:
            logger.warning(f"⚠️  Directory missing: {directory}/ (will be created)")
            os.makedirs(directory, exist_ok=True)

# Background-task tracking so /health can report liveness signals.
_health_state = {
    "scheduler_task": None,        # asyncio.Task for check_template_schedules
    "prune_task": None,            # asyncio.Task for memory_prune_loop
    "live_sync_task": None,        # asyncio.Task for live_sync.live_sync_loop
    "api_task": None,              # asyncio.Task for REST API uvicorn server (opt-in)
    "last_error_at": None,         # ISO timestamp of last unhandled exception
    "last_error_msg": None,        # one-line summary
}


def _rest_api_enabled() -> bool:
    """Whether to spin up the REST API alongside the bot.

    Default OFF — the API has no authentication yet (PR 3 adds it), so
    we don't expose it unless the operator explicitly opts in via
    `REST_API_ENABLED=true`. When enabled, it binds to localhost only;
    use a reverse proxy or SSH tunnel for access until auth lands.
    """
    return os.environ.get("REST_API_ENABLED", "").strip().lower() in ("true", "1", "yes", "on")


async def _run_rest_api_server():
    """Start the FastAPI app under uvicorn on a separate port.

    Binds to 127.0.0.1 by default. The port is configurable via
    REST_API_PORT (default 8081 — distinct from the existing /health
    server on 8080).
    """
    import uvicorn

    from api.main import app as api_app

    port = int(os.environ.get("REST_API_PORT", "8081"))
    host = os.environ.get("REST_API_HOST", "127.0.0.1")
    # Without this, request.client.host is always the immediate TCP peer —
    # in the documented deployment (docker-compose.yml: "Port 8081 is
    # intentionally NOT exposed to the host, [the proxy] reaches it over
    # the internal Docker network instead") that peer is the same internal
    # proxy hop for every external visitor, so every anonymous rate-limit
    # bucket (api/rate_limit.py's IP-keyed bucket, tg_verify.py's 5-req/60s
    # login limiter) collapses onto one shared bucket for the whole user
    # base. proxy_headers=True makes uvicorn parse X-Forwarded-For and
    # rewrite request.client to the real visitor IP. forwarded_allow_ips
    # controls which direct peers are trusted to set that header.
    #
    # With "*", uvicorn takes the LEFT-MOST X-Forwarded-For entry — and
    # keeping the port off the host is NOT enough to make that safe. The
    # visitor writes that entry: Cloudflare and Nginx append to whatever
    # X-Forwarded-For the visitor sent, so "6.6.6.6, <real>, <cloudflared>"
    # arrives here and request.client becomes 6.6.6.6 — a free rate-limit
    # bypass. "*" is safe only because the proxy in front REPLACES the
    # header with one value the visitor can't forge (blobsystems'
    # nginx/conf.d/rollcall.conf sets it to $http_cf_connecting_ip). Any
    # proxy put in front of this must do the same; if the port is ever
    # published to the host, tighten TRUSTED_PROXY_IPS to that proxy's
    # IP/CIDR as well.
    config = uvicorn.Config(
        api_app,
        host=host,
        port=port,
        lifespan="on",
        log_level="info",
        access_log=False,  # the FastAPI app already logs; access log is noisy here
        proxy_headers=True,
        forwarded_allow_ips=os.environ.get("TRUSTED_PROXY_IPS", "*"),
    )
    server = uvicorn.Server(config)
    await server.serve()


# How long the bot may receive NOTHING AT ALL before /health calls it degraded.
# Generous on purpose: a quiet group overnight is normal and must never page
# anyone. The outage this exists for lasted three days, so a day of total
# silence is already far past anything legitimate.
UPDATE_STALE_SECONDS = int(float(os.environ.get("UPDATE_STALE_HOURS", "24")) * 3600)


def _task_alive(task) -> bool:
    return task is not None and not task.done()


async def health_check(request):
    """Deeper /health: checks DB, Telegram API, background-task liveness,
    and recent-error window. Used by container orchestration."""
    problems = []
    try:
        me = await asyncio.wait_for(bot.get_me(), timeout=10)
        bot_status = f"@{me.username}"
    except asyncio.TimeoutError:
        problems.append("telegram_api_timeout")
        bot_status = "TIMEOUT"
    except Exception as e:
        problems.append(f"telegram_api_error: {type(e).__name__}")
        bot_status = "ERROR"

    db_ok = False
    try:
        db_ok = db_ping()
        if not db_ok:
            problems.append("db_ping_failed")
    except Exception as e:
        problems.append(f"db_error: {type(e).__name__}")

    from db import get_pool_stats
    pool_stats = get_pool_stats()
    if pool_stats and pool_stats.get("saturated"):
        problems.append(f"db_pool_saturated_{pool_stats['in_use']}/{pool_stats['max']}")

    # Uptime/downtime is deliberately never a `problem`: being back up after
    # an outage is good news, and a 503 here would make Docker restart the bot
    # for having once been down — useless and self-perpetuating.
    import uptime as _uptime

    backup_state = backup_freshness()
    if backup_state["status"] in ("STALE", "MISSING"):
        problems.append(f"backup_{backup_state['status'].lower()}")

    # Off-site copy. Like the local backup signal it is reported but never
    # made a 503 — the bot is serving fine, and restarting it fixes nothing
    # about a remote that is rejecting writes. NA (no RCLONE_REMOTE) is not a
    # problem: off-site backup is a choice, and an operator who hasn't made it
    # should not be shown a fault they didn't cause.
    remote_state = remote_sync_freshness()
    if remote_state["status"] in ("STALE", "MISSING"):
        problems.append(f"offsite_{remote_state['status'].lower()}")

    # Nightly data audit (stats/money/rollcalls/owners checked on the newest
    # backup). Reported, never a 503 — same reasoning as backup= above.
    audit_state = audit_status()
    if audit_state["status"] == "FAIL":
        problems.append(f"data_audit_{audit_state['problems']}_problems(make_data-audit)")
    elif audit_state["status"] in ("ERROR", "STALE"):
        problems.append(f"data_audit_{audit_state['status'].lower()}")

    from check_reminders import _active_loops
    scheduler_ok = _task_alive(_health_state["scheduler_task"])
    prune_ok = _task_alive(_health_state["prune_task"])
    if not scheduler_ok:
        problems.append("template_scheduler_dead")
    if not prune_ok:
        problems.append("memory_prune_dead")
    # Not started yet (None) is startup, not a fault.
    if _health_state["live_sync_task"] is not None and not _task_alive(_health_state["live_sync_task"]):
        problems.append("live_sync_dead")

    # Is the bot actually RECEIVING anything? Every signal above answers
    # "is this subsystem alive"; none answered the one thing the bot exists
    # to do. In Sept 2026 button presses stopped being delivered for three
    # days while every one of those signals stayed green.
    #
    # DEGRADED only when NOTHING of any type has arrived for the threshold,
    # and only once we have seen traffic at least once. A per-type alarm
    # would cry wolf on any group that happens not to use buttons, and a
    # never-yet-received alarm would fire on every fresh install.
    from bot_state import update_ages, seconds_since_any_update
    _ages = update_ages()
    _quiet = seconds_since_any_update()
    if _quiet is not None and _quiet >= UPDATE_STALE_SECONDS:
        problems.append(f"no_updates_{_uptime.format_duration(_quiet).replace(' ', '')}")

    # Unambiguous, and the one that can safely page a human: Telegram itself
    # says it will not deliver something we asked for.
    from bot_state import _delivery_state
    if _delivery_state.get("missing"):
        problems.append("undelivered_" + "+".join(_delivery_state["missing"]))
    updates_part = (
        " updates=" + ",".join(
            f"{k}:{_uptime.format_duration(v).replace(' ', '')}" for k, v in _ages.items())
        if _ages else " updates=none_yet"
    )

    cache_size = len(manager._cache)
    from bot_state import _last_error_state
    last_err = _last_error_state.get('at')
    last_err_msg = _last_error_state.get('msg')

    pool_part = (
        f" pool={pool_stats['in_use']}/{pool_stats['max']}(peak={pool_stats['high_water']})"
        if pool_stats else ""
    )
    up_part = f" up={_uptime.format_duration(_uptime.uptime_seconds()).replace(' ', '')}"
    _gap = _uptime.boot_gap()
    if _gap:
        up_part += f" last_downtime={_uptime.format_duration(_gap['sec']).replace(' ', '')}"

    status_text = (
        f"bot={bot_status} db={'ok' if db_ok else 'FAIL'}{pool_part} "
        f"scheduler={'ok' if scheduler_ok else 'DEAD'} "
        f"prune={'ok' if prune_ok else 'DEAD'} "
        f"backup={backup_state['label']} "
        f"offsite={remote_state['label']} "
        f"audit={audit_state['label']}"
        f"{up_part}"
        f"{updates_part} "
        f"chats={cache_size} reminder_loops={len(_active_loops)}"
    )
    if last_err:
        status_text += f" last_error={last_err}({last_err_msg or '?'})"
    if problems:
        status_text = "DEGRADED " + ",".join(problems) + " | " + status_text

    # 503 only when DB or Telegram are unreachable — degraded background
    # tasks should be visible but not flap container restarts. A stale backup
    # is deliberately NOT in this list: the bot is serving fine, and returning
    # 503 would make Docker's healthcheck restart a healthy bot because a
    # snapshot is old — which fixes nothing and loses the running state.
    status_code = 503 if ("db_ping_failed" in problems or "telegram_api_error" in [p.split(":")[0] for p in problems]) else 200
    return web.Response(text=status_text, status=status_code)
    
async def ping(request):
    """Simple ping endpoint"""
    return web.Response(text="pong", status=200)


async def webhook_handler(request):
    """Receive Telegram updates via webhook POST.

    Telegram echoes WEBHOOK_SECRET_TOKEN back as this header on every
    genuine call (set via secret_token= on set_webhook) — without checking
    it, anyone who discovers the webhook URL (not itself secret) could POST
    a forged Update and have it processed as if Telegram sent it.
    """
    import hmac
    import telebot
    if request.content_type != 'application/json':
        return web.Response(status=403)
    if not hmac.compare_digest(
        request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""),
        WEBHOOK_SECRET_TOKEN or "",
    ):
        logger.warning("Webhook handler: rejected request with missing/invalid secret token")
        return web.Response(status=403)
    try:
        json_body = await request.json()
        update = telebot.types.Update.de_json(json_body)
        await bot.process_new_updates([update])
        return web.Response(status=200)
    except Exception as e:
        logger.error(f"Webhook handler error: {e}")
        return web.Response(status=500)


# Tracked for clean shutdown so we don't leak the TCP listener on container restart.
_app_runner_ref = {"runner": None}


async def start_health_server():
    """Start HTTP health check server (and webhook endpoint if WEBHOOK_URL is set)."""
    app = web.Application()
    app.router.add_get('/health', health_check)
    app.router.add_get('/ping', ping)

    if WEBHOOK_URL:
        app.router.add_post('/webhook', webhook_handler)

    runner = web.AppRunner(app)
    await runner.setup()
    _app_runner_ref["runner"] = runner

    # Use port from environment or default to 8080
    port = int(os.getenv('HEALTH_CHECK_PORT', '8080'))
    site = web.TCPSite(runner, '0.0.0.0', port)
    await site.start()

    logger.info(f"✅ Health check server running on http://0.0.0.0:{port}")
    logger.info(f"   - Health: http://localhost:{port}/health")
    logger.info(f"   - Ping:   http://localhost:{port}/ping")
    if WEBHOOK_URL:
        logger.info(f"   - Webhook: POST http://localhost:{port}/webhook  →  {WEBHOOK_URL}")


async def register_commands():
    """Register bot commands at two scopes:
    - default: only commands everyone can run (voting, lists, stats, help)
    - chat administrators: full set including admin-only commands

    Pulls from the COMMANDS registry in commands_registry.py — the single
    source of truth. Adding/renaming a command means editing only that file
    and the matching handler; this function picks it up automatically.

    super_admin-scoped commands (e.g. /broadcast) are intentionally not in
    either menu — they're documented in /help admin but hidden from the
    Telegram menu so non-owners don't see permission errors."""
    import telebot.types as ttypes
    from commands_registry import menu_entries, USER_CATEGORY_ORDER, ADMIN_CATEGORY_ORDER

    # menu_entries() groups each scope by the same category order /help uses
    # and prefixes every summary with its category emoji — Telegram's menu is
    # a flat list, so the emoji banding is the only grouping cue it can show.
    user_commands = [
        ttypes.BotCommand(name, summary)
        for name, summary in menu_entries("user", USER_CATEGORY_ORDER)
    ]
    admin_commands = user_commands + [
        ttypes.BotCommand(name, summary)
        for name, summary in menu_entries("admin", ADMIN_CATEGORY_ORDER)
    ]

    # Default scope (regular members in groups + private chats): user commands only
    await bot.set_my_commands(user_commands, scope=ttypes.BotCommandScopeDefault())
    # Chat-admin scope: full admin command set. Telegram shows this list only
    # to users with admin rights in the group.
    try:
        await bot.set_my_commands(
            admin_commands,
            scope=ttypes.BotCommandScopeAllChatAdministrators(),
        )
    except Exception as e:
        # Older telebot or transient API failures shouldn't block startup.
        logger.warning(f"Failed to register admin-scoped commands (continuing): {e}")

    logger.info(
        f"✅ Bot commands registered — {len(user_commands)} for users, "
        f"{len(admin_commands)} for chat admins"
    )


async def memory_prune_loop(interval_seconds: int = 600):
    """Drop stale entries from in-memory state on a fixed interval.

    Long-lived bots accumulate entries in `_rate_limits`, `_buzz_cooldowns`,
    pending-action dicts, panel msg ids, and per-chat erc locks. None of these
    grow huge per chat, but they never shrink either — over weeks of uptime
    that's a slow leak. This loop bounds them."""
    from bot_state import (
        _rate_limits, _buzz_cooldowns, _pending_deletes, _pending_overrides,
        _pending_proxy_add, _pending_reconf, _pending_subsidy_input,
        _pending_payment_input, _pending_cancel_reason, _prune_pending,
        _panel_msg_ids, _sched_selection,
        _group_warning_cooldowns, _ghost_selections, _ghost_show_out,
        _admin_yes,
    )
    from handlers.dues import (_settle_nudge_msgs, _pending_colupi,
                               _pending_colupi_input, _pending_upi_input)
    from handlers.players import _pending_player_input
    from services import presence as presence_svc

    RATE_LIMIT_AGE = 300   # individual vote rate-limit window is 2s; 5 min is well past stale
    BUZZ_COOLDOWN_AGE = 300  # /buzz cooldown is 30s; 5 min flushes any straggler
    # Must stay well past _GROUP_WARNING_COOLDOWN_SECONDS (1 day) — pruning
    # an entry before its own cooldown expires would just let the warning
    # re-fire early, defeating the point. 7 days only cleans up chats whose
    # underlying condition is long since resolved.
    GROUP_WARNING_COOLDOWN_AGE = 7 * 24 * 60 * 60
    # _sched_selection entries are bare sets with no timestamp (unlike the
    # _pending_* dicts), so they can't use _prune_pending. An abandoned
    # /schedule_template multi-select panel leaves its entry forever — bound
    # growth with a blunt size guard instead of per-entry aging.
    SCHED_SELECTION_MAX = 500
    # Same problem, same remedy, for two more untimestamped dicts:
    #   _ghost_selections   — dropped only when the ghost flow completes; an
    #                         abandoned panel leaks one entry. Safe to evict:
    #                         it is mirrored to ghost_selections in the DB and
    #                         reloaded on demand.
    #   _settle_nudge_msgs  — one entry per ended dues game, dropped only when
    #                         that game is settled. Evicting just loses the
    #                         later unpin, which is the same already-documented
    #                         outcome as a restart; the button keeps working
    #                         because it re-reads DB state.
    # Both are keyed per chat+rollcall, so these caps are far above any
    # realistic working set and only bite on genuinely abandoned entries.
    #   _ghost_show_out     — the same abandoned-panel leak as _ghost_selections
    #                         (it is that panel's expand/collapse flag) but it
    #                         is a set, not a dict, and was missed when the
    #                         others were capped. Pure display state: evicting
    #                         it just collapses the late-drop-out section next
    #                         time the panel renders.
    GHOST_SELECTIONS_MAX = 500
    GHOST_SHOW_OUT_MAX = 500
    SETTLE_NUDGE_MAX = 500

    def _cap_oldest(d: dict, maxlen: int) -> None:
        """Drop oldest entries (dicts keep insertion order) down to maxlen,
        rather than clearing wholesale — keeps live flows working."""
        excess = len(d) - maxlen
        if excess > 0:
            for k in list(d)[:excess]:
                d.pop(k, None)

    while True:
        try:
            now = datetime.now().timestamp()

            # Timestamp-keyed dicts
            for k in [k for k, ts in _rate_limits.items() if now - ts > RATE_LIMIT_AGE]:
                _rate_limits.pop(k, None)
            for k in [k for k, ts in _buzz_cooldowns.items() if now - ts > BUZZ_COOLDOWN_AGE]:
                _buzz_cooldowns.pop(k, None)
            for k in [k for k, ts in _group_warning_cooldowns.items() if now - ts > GROUP_WARNING_COOLDOWN_AGE]:
                _group_warning_cooldowns.pop(k, None)

            # Pending-action dicts (already have a 1h TTL)
            _prune_pending(_pending_deletes)
            _prune_pending(_pending_overrides)
            _prune_pending(_pending_proxy_add)
            _prune_pending(_pending_reconf)
            _prune_pending(_pending_subsidy_input)
            _prune_pending(_pending_payment_input)
            _prune_pending(_pending_cancel_reason)
            # The UPI prompts used to be pruned only when the next one was
            # armed — a group that never armed another kept one forever.
            _prune_pending(_pending_colupi)
            _prune_pending(_pending_colupi_input)
            _prune_pending(_pending_upi_input)
            _prune_pending(_pending_player_input)

            if len(_sched_selection) > SCHED_SELECTION_MAX:
                _sched_selection.clear()

            _cap_oldest(_ghost_selections, GHOST_SELECTIONS_MAX)
            _cap_oldest(_settle_nudge_msgs, SETTLE_NUDGE_MAX)
            # A set has no insertion-order eviction helper; it is display-only
            # state, so clearing wholesale past the cap is acceptable.
            if len(_ghost_show_out) > GHOST_SHOW_OUT_MAX:
                _ghost_show_out.clear()
            # is_chat_admin's one-minute "yes" answers (also capped at 4096
            # where they are written): drop the expired ones.
            _mono = time.monotonic()
            for k in [k for k, exp in _admin_yes.items() if exp <= _mono]:
                _admin_yes.pop(k, None)

            # Per-chat state — clean entries for chats whose rollcalls are
            # all gone, or panel ids past the current rollcall count.
            for cid, chat in list(manager._cache.items()):
                rc_count = len(chat.get('rollCalls', []))
                for key in list(_panel_msg_ids):
                    c, rc_num = key
                    if c == cid and rc_num > rc_count:
                        _panel_msg_ids.pop(key, None)

            # Drop erc locks for chats with no active rollcalls and no waiter
            for cid in list(manager._erc_locks):
                chat = manager._cache.get(cid)
                if (not chat or not chat.get('rollCalls')) and not manager._erc_locks[cid].locked():
                    manager._erc_locks.pop(cid, None)

            # Drop stale web-presence sessions
            presence_svc.prune()

            # Purge dead single-use login tokens.
            #   web_verify_tokens       — deep-link verify, TTL 10 min, purge after 1 h.
            #   web_direct_login_tokens — /weblogin links, TTL 7 days. Nothing
            #       ever deleted these, so used and expired rows accumulated for
            #       the life of the deployment. Purged a generous 30 days past
            #       expiry rather than on use, so a member who clicks a spent
            #       link still gets "this link was already used" instead of a
            #       bare "invalid link" for a month afterwards.
            try:
                from db import get_connection, release_connection, db_type as _db_type
                _conn = get_connection()
                _cur = _conn.cursor()
                if _db_type == 'postgresql':
                    _cur.execute("DELETE FROM web_verify_tokens WHERE expires_at < NOW() - INTERVAL '1 hour'")
                    _cur.execute("DELETE FROM web_direct_login_tokens WHERE expires_at < NOW() - INTERVAL '30 days'")
                    # email_login_codes — email sign-in, TTL 15 min, epoch seconds.
                    _cur.execute("DELETE FROM email_login_codes WHERE expires_at < %s",
                                 (int(time.time()) - 86400,))
                else:
                    _cur.execute("DELETE FROM web_verify_tokens WHERE expires_at < datetime('now', '-1 hour')")
                    _cur.execute("DELETE FROM web_direct_login_tokens WHERE expires_at < datetime('now', '-30 days')")
                    _cur.execute("DELETE FROM email_login_codes WHERE expires_at < ?",
                                 (int(time.time()) - 86400,))
                _conn.commit()
                _cur.close()
                if _db_type == 'postgresql':
                    release_connection(_conn)
            except Exception:
                logger.exception("Error pruning expired login tokens")

            logger.debug(
                f"prune: rl={len(_rate_limits)} buzz={len(_buzz_cooldowns)} "
                f"gwc={len(_group_warning_cooldowns)} "
                f"pd={len(_pending_deletes)} po={len(_pending_overrides)} "
                f"ppa={len(_pending_proxy_add)} pr={len(_pending_reconf)} "
                f"panel={len(_panel_msg_ids)} erc_locks={len(manager._erc_locks)}"
            )
        except Exception:
            logger.exception("Error in memory_prune_loop")

        await asyncio.sleep(interval_seconds)


async def _announce_downtime() -> None:
    """DM the operator how long the bot was down, once Telegram is back.

    Deliberately sent from here rather than at boot: the common reason for a
    long gap is that the network was down, in which case a message sent at
    boot goes nowhere and the outage is never reported at all. This runs on
    both paths into a live connection — the clean start and the reconnect
    after _telegram_retry_loop() — so "we're back, and here's the damage"
    lands the moment there is a wire to send it on.

    Routine restarts are filtered out by DOWNTIME_MIN_MINUTES in uptime.py,
    not here: a deploy must not page anyone, or real outages stop being read.
    """
    try:
        import uptime as _uptime
        gap = _uptime.boot_gap()
        if not gap or not gap.get("announce"):
            return

        target = os.environ.get("WATCHDOG_CHAT_ID", "").strip() or (
            str(ADMINS[0]) if ADMINS else ""
        )
        if not target:
            logger.info("⏱  Downtime not announced — no WATCHDOG_CHAT_ID or ADMIN1 set")
            return

        import pytz
        tz = pytz.timezone(os.environ.get("TZ", "Asia/Kolkata"))
        fmt = "%Y-%m-%d %H:%M %Z"
        went = datetime.fromtimestamp(gap["from"], tz).strftime(fmt)
        back = datetime.fromtimestamp(gap["to"], tz).strftime(fmt)
        s = _uptime.summary()

        lines = [
            f"✅ RollCall is back — down for about {_uptime.format_duration(gap['sec'])}.",
            "",
            f"Last seen alive: {went}",
            f"Back up:         {back}",
        ]
        if s["availability"] is not None:
            lines.append(
                f"\nLast {s['days']}d: {s['availability']:.2f}% up, "
                f"{s['outages']} outage(s), "
                f"{_uptime.format_duration(s['downtime_sec'])} total down."
            )
        await bot.send_message(int(target), "\n".join(lines),
                               disable_web_page_preview=True)
        logger.info(f"⏱  Downtime announced to {target}: {gap['sec']}s")
    except Exception:
        # A failed announcement must never stop the bot coming back up — the
        # gap is already durably in the downtime log, and /health still shows
        # it. Logging is the whole recovery path here.
        logger.exception("⚠️  Could not announce downtime")


def _announce_release() -> None:
    """Post a newly deployed release to every group, once
    (services/release_notes.py). After Telegram is reachable, like the
    downtime notice; in the background so a long post never holds up
    polling. A restart, reconnect or same-version fix posts nothing."""
    try:
        from services.release_notes import announce_new_release
        from utils.tasks import spawn
        spawn(announce_new_release(bot, list(ADMINS)))
    except Exception:
        logger.exception("release announcement not started")


async def _post_connect_setup(me) -> None:
    """Register commands and wire Mini App button after a successful Telegram connection."""
    try:
        await register_commands()
    except Exception as e:
        logger.warning(f"⚠️  Failed to register bot commands: {e}")

    await _announce_downtime()
    _announce_release()

    if _rest_api_enabled():
        _miniapp_url = os.environ.get("MINIAPP_URL", "").strip()
        if _miniapp_url:
            try:
                from telebot.types import MenuButtonWebApp, WebAppInfo
                await bot.set_chat_menu_button(
                    menu_button=MenuButtonWebApp(
                        type="web_app",
                        text="Open RollCall",
                        web_app=WebAppInfo(url=_miniapp_url),
                    )
                )
                logger.info(f"✅ Mini App menu button set → {_miniapp_url}")
            except Exception as _e:
                logger.warning(f"⚠️  Could not set Mini App menu button: {_e}")


async def _telegram_retry_loop():
    """Retry get_me() every 60 s until Telegram is reachable. Returns the Me object.

    Called when Telegram is unreachable at startup.  The bot stays in degraded
    mode (REST API + web voting active) while this loop runs; once it succeeds
    the caller proceeds to register commands and start polling/webhook normally.
    """
    from bot_state import _telegram_status
    RETRY_INTERVAL = 60
    attempt = 0
    while True:
        attempt += 1
        await asyncio.sleep(RETRY_INTERVAL)
        logger.info(f"⏳ Telegram retry #{attempt} …")
        try:
            me = await asyncio.wait_for(bot.get_me(), timeout=15)
            logger.info("=" * 60)
            logger.info(f"✅ Telegram reachable again (attempt #{attempt})")
            logger.info(f"   Bot: {me.first_name}  @{me.username}")
            logger.info("=" * 60)
            _telegram_status["ok"] = True
            _telegram_status["bot_username"] = f"@{me.username}"
            _telegram_status["checked_at"] = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")
            return me
        except Exception as e:
            logger.info(
                f"⏳ Still unreachable ({type(e).__name__}) — next retry in {RETRY_INTERVAL}s"
            )
            _telegram_status["checked_at"] = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")


async def _recover_telegram_panels() -> None:
    """Send Telegram rollcall panels for rollcalls started via web admin while offline.

    When Telegram was down, admins could start rollcalls through the web UI.
    Those rollcalls exist in the DB but were never announced in the group chat.
    This fires once after the bot reconnects and posts a panel for each.
    """
    from bot_state import _panel_msg_ids
    from handlers.lifecycle import show_panel_for_rollcall

    pending = []
    for cid, chat in list(manager._cache.items()):
        rcs = chat.get("rollCalls", [])
        for i, rc in enumerate(rcs):
            if (
                getattr(rc, "panel_msg_id", None) is None
                and (cid, i + 1) not in _panel_msg_ids
            ):
                pending.append((cid, i + 1, getattr(rc, "title", "Untitled")))

    if not pending:
        logger.info("📋 No offline-started rollcalls to announce")
        return

    logger.info(f"📋 Announcing {len(pending)} rollcall(s) started while Telegram was offline")
    for cid, rc_num, title in pending:
        try:
            await show_panel_for_rollcall(cid, rc_num, force_new=True)
            from handlers.lifecycle import post_setup_note
            await post_setup_note(cid, rc_num)
            logger.info(f"  ✅ Announced: chat {cid} rollcall #{rc_num} '{title}'")
        except Exception as e:
            logger.warning(f"  ⚠️  Could not announce rollcall {cid}#{rc_num}: {e}")


# Irregular handler-bucket names — everything else is f"{update_type}_handlers".
_HANDLER_BUCKET_ALIASES = {
    "inline_query": "inline_handlers",
    "chosen_inline_result": "chosen_inline_handlers",
}

# Floor, used only if introspection somehow finds nothing. Never the normal
# path: it exists so a telebot rename degrades to "the bot still works" rather
# than "the bot silently receives nothing".
_MINIMUM_UPDATES = ["message", "callback_query"]


def allowed_updates() -> list:
    """The update types this bot actually handles, derived from its handlers.

    Passed explicitly on every poll and webhook registration, because Telegram
    REMEMBERS this list server-side per bot and reuses it for any later call
    that omits the parameter — across restarts, redeploys, and deleteWebhook,
    which does not reset it.

    On 2026-09-21 this deployment's stored list was:

        ["message", "edited_message", "channel_post", "edited_channel_post"]

    with callback_query absent, so Telegram stopped delivering button presses
    entirely. Typed commands worked perfectly; every inline panel button was
    dead and completely silent, because the update never reached the process.
    Nothing could log it and /health could not see it — get_me() succeeds fine
    on a bot that is receiving nothing.

    Derived rather than hard-coded so that registering a new handler type
    cannot silently fail to arrive: the list follows the handlers instead of
    having to be remembered alongside them.
    """
    try:
        from telebot import util as _tb_util
        found = [
            t for t in _tb_util.update_types
            if getattr(bot, _HANDLER_BUCKET_ALIASES.get(t, f"{t}_handlers"), None)
        ]
    except Exception:
        logger.exception("⚠️  Could not derive allowed_updates — using the minimum set")
        return list(_MINIMUM_UPDATES)

    missing = [t for t in _MINIMUM_UPDATES if t not in found]
    if missing:
        logger.warning(
            "⚠️  No handlers found for %s — asking Telegram for them anyway", missing
        )
        found.extend(missing)
    return found


async def _run_polling_or_webhook() -> None:
    """Start the Telegram listener (webhook or long-poll) and block until shutdown."""
    if WEBHOOK_URL:
        logger.info(f"🔗 Webhook mode enabled → {WEBHOOK_URL}")
        logger.info("🚀 Bot is now running via webhook...")
        logger.info("=" * 60)
        await bot.remove_webhook()
        await bot.set_webhook(url=WEBHOOK_URL, secret_token=WEBHOOK_SECRET_TOKEN,
                              allowed_updates=allowed_updates())
        logger.info("✅ Webhook registered with Telegram")
        await asyncio.Event().wait()
    else:
        # Always clear any stale webhook before starting long-poll.
        # If WEBHOOK_URL was previously set and then removed from .env,
        # Telegram keeps routing updates to the old (now dead) URL and
        # infinity_polling never receives anything — and logs nothing.
        try:
            await bot.remove_webhook()
            logger.info("✅ Webhook cleared — long-poll mode active")
        except Exception as _wh_err:
            logger.warning(f"⚠️  Could not clear webhook (continuing): {_wh_err}")
        logger.info("🚀 Bot is now running via long-polling...")
        logger.info("Press Ctrl+C to stop")
        logger.info("=" * 60)
        _allowed = allowed_updates()
        logger.info(f"📥 Requesting update types: {', '.join(_allowed)}")
        await bot.infinity_polling(
            timeout=10,         # long-poll: Telegram responds in ≤10s
            request_timeout=35, # aiohttp HTTP timeout: 25s headroom over long-poll
            skip_pending=True,
            interval=1,         # 1s backoff between retries to avoid hammering
            # Always sent, never left to Telegram's remembered value — see
            # allowed_updates(). Omitting it is what made every panel button
            # dead and silent for days in Sept 2026.
            allowed_updates=_allowed,
        )


async def main():
    """Main bot execution with graceful shutdown"""
    logger.info("=" * 60)
    logger.info("🤖 Starting RollCall Telegram Bot")
    logger.info("=" * 60)

    # Log what's actually running before anything else has a chance to fail
    # — the two things a deploy can silently get wrong are the CODE (did the
    # build pick up the commit you think it did) and the DEPENDENCIES (did
    # the lock file's pins actually land). Best-effort and self-contained;
    # see version_info.py for why it never imports anything that could fail.
    try:
        import version_info
        version_info.log_startup_banner(
            logger,
            db_type=db_type,
            database_url=DATABASE_URL or "",
            rest_api_enabled=_rest_api_enabled(),
        )
    except Exception:
        logger.exception("⚠️  Could not log version banner — continuing")

    # Validate environment
    validate_environment()
    
    # Initialize database
    # Verify database connectivity
    try:
        logger.info("Verifying database connectivity...")
        if not db_ping():
            raise Exception("Database ping failed")
        logger.info("✅ Database connectivity verified")
    except Exception as e:
        logger.error(f"❌ Database verification failed: {e}")
        sys.exit(1)

    # How long were we gone? The heartbeat stamp is in the database, so this
    # is the first point it can be read. Runs before anything that can block
    # (Telegram, backfills) so the measured gap is the outage, not our own
    # startup work. Announcing it needs Telegram, which may still be the
    # thing that is down — that happens later, in _post_connect_setup().
    # Restore inbound-update stamps so a restart doesn't reset the clock and
    # hide days of silence behind a fresh-looking timestamp.
    try:
        from bot_state import load_update_state
        load_update_state()
    except Exception:
        logger.exception("⚠️  Could not restore inbound-update stamps")

    try:
        import uptime as _uptime
        _gap = _uptime.record_boot_gap()
        if _gap:
            logger.info(
                f"⏱  Previous run last seen {_uptime.format_duration(_gap['sec'])} ago "
                f"— downtime {'will be announced' if _gap['announce'] else 'below alert threshold'}"
            )
    except Exception:
        logger.exception("⚠️  Could not measure downtime — continuing")

    # Give every Telegram user this app already knows an app-local principal.
    # Without this the backfill never runs and principals exist only for people
    # who sign in after the deploy, so "the same person" would mean two
    # different things either side of it. Idempotent (bindings are UNIQUE), so
    # every later boot is a no-op, and best-effort — identity groundwork must
    # never be the reason the bot fails to start.
    try:
        from services import principals as _principals
        _created = await asyncio.to_thread(_principals.backfill_from_telegram)
        if _created:
            logger.info(f"✅ Created {_created} app-local principal(s) for existing users")
    except Exception:
        logger.exception("⚠️  Principal backfill failed — continuing without it")

    # Guests from before the permanent ids, or left out by a failure. Writes
    # only what is missing; in one go, or a vote could land half-way through.
    try:
        from services import guest_ids as _guest_ids
        _guest_ids.build_all()
    except Exception:
        logger.exception("⚠️  Guest ids not filed — continuing without them")

    # Undo no-show marks on cancelled games (they were reviewable before
    # 10.9). Idempotent — each event is claimed once — and best-effort.
    try:
        import db as _db_repair
        for _ev in await asyncio.to_thread(_db_repair.reverse_ghosts_on_cancelled_rollcalls):
            logger.info(
                "👻 Reversed no-show on cancelled game: chat=%s rollcall=%s %s",
                _ev["chat_id"], _ev["rollcall_id"], _ev.get("proxy_name") or _ev.get("user_name"))
    except Exception:
        logger.exception("⚠️  Cancelled-game ghost repair failed — continuing")

    # Start health check server early so the container is always observable.
    try:
        await start_health_server()
    except Exception as e:
        logger.warning(f"⚠️  Health check server failed to start: {e}")
        logger.warning("Continuing without health check endpoint...")

    # Start REST API early so web voting works even when Telegram is unreachable.
    if _rest_api_enabled():
        _api_task = asyncio.create_task(_run_rest_api_server())
        _api_task.add_done_callback(_log_task_exc)
        _health_state["api_task"] = _api_task
        _api_port = int(os.environ.get("REST_API_PORT", "8081"))
        _api_host = os.environ.get("REST_API_HOST", "127.0.0.1")
        logger.info(f"✅ REST API server started on http://{_api_host}:{_api_port}/api/v1 (docs: /api/docs)")

    # Start template auto-scheduler (persistent background task)
    _sched_task = asyncio.create_task(check_template_schedules())
    _sched_task.add_done_callback(_log_task_exc)
    _health_state["scheduler_task"] = _sched_task
    logger.info("✅ Template scheduler started")

    # Start periodic memory pruning (keeps long-lived in-memory state bounded)
    _prune_task = asyncio.create_task(memory_prune_loop())
    _prune_task.add_done_callback(_log_task_exc)
    _health_state["prune_task"] = _prune_task
    logger.info("✅ Memory prune loop started")

    # Live Telegram messages (panels, sheets, who-owes, penalties, review
    # prompts) follow changes made from any surface — live_sync.py.
    from live_sync import live_sync_loop
    _sync_task = asyncio.create_task(live_sync_loop())
    _sync_task.add_done_callback(_log_task_exc)
    _health_state["live_sync_task"] = _sync_task

    # Get bot information — non-fatal: Telegram may be temporarily unreachable
    # (network block, outage) but the REST API / web voting should still work.
    telegram_available = False
    try:
        me = await bot.get_me()
        telegram_available = True
        logger.info("=" * 60)
        logger.info(f"✅ Bot authenticated successfully!")
        logger.info(f"   Bot Name: {me.first_name}")
        logger.info(f"   Username: @{me.username}")
        logger.info(f"   Bot ID:   {me.id}")
        logger.info("=" * 60)
    except Exception as e:
        logger.warning(f"⚠️  Telegram unreachable at startup: {e}")
        logger.warning("Running in degraded mode — web/REST API available, bot polling will retry when Telegram is reachable")

    # Publish status so REST /health and web UI can surface it.
    from bot_state import _telegram_status
    from datetime import timezone
    _telegram_status["ok"] = telegram_available
    _telegram_status["checked_at"] = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")
    if telegram_available:
        _telegram_status["bot_username"] = f"@{me.username}"
        # Persist for the web layer's "create your own group" deep link —
        # survives Telegram-down restarts where get_me() fails.
        try:
            from db import set_system_config
            set_system_config("bot_username", me.username or "")
        except Exception:
            logger.warning("Could not persist bot_username to system_config")

    if telegram_available:
        await _post_connect_setup(me)

    # Resume reminder/auto-close loops for rollcalls already in DB with a finalizeDate.
    # Without this, any rollcall created before a bot restart would never auto-close.
    await resume_reminder_loops()
    logger.info("✅ Reminder loop resumption complete")

    # Start bot — with self-healing retry if Telegram was unreachable at startup
    try:
        if not telegram_available:
            logger.info("⏳ Telegram unreachable — auto-retry every 60s; REST API + web voting active")
            me = await _telegram_retry_loop()
            await _post_connect_setup(me)
            # Re-run reminder loops: new rollcalls may have been created via web while offline
            await resume_reminder_loops()
            # Post panels for any rollcalls started via web admin during the outage
            await _recover_telegram_panels()

        await _run_polling_or_webhook()
    except KeyboardInterrupt:
        logger.info("\n" + "=" * 60)
        logger.info("⏹️  Received shutdown signal (Ctrl+C)")
    except Exception as e:
        logger.error(f"❌ Bot error: {e}", exc_info=True)
    finally:
        logger.info("=" * 60)
        logger.info("🛑 Shutting down gracefully...")

        if WEBHOOK_URL:
            try:
                await bot.remove_webhook()
                logger.info("✅ Webhook removed")
            except Exception as e:
                logger.error(f"⚠️  Error removing webhook: {e}")

        try:
            await bot.close_session()
            logger.info("✅ Bot session closed")
        except Exception as e:
            logger.error(f"⚠️  Error closing bot session: {e}")

        try:
            manager.clear_cache()
            logger.info("✅ Manager cache cleared")
        except Exception as e:
            logger.error(f"⚠️  Error clearing cache: {e}")

        # Release the health-check port so the next container start can bind it.
        try:
            if _app_runner_ref.get("runner") is not None:
                await _app_runner_ref["runner"].cleanup()
                logger.info("✅ Health check server stopped")
        except Exception as e:
            logger.error(f"⚠️  Error stopping health server: {e}")

        logger.info("=" * 60)
        logger.info("👋 Goodbye!")
        logger.info("=" * 60)


def setup_global_exception_handler():
    """Install global exception handler to catch unhandled exceptions"""
    def exception_handler(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        logger.critical(
            "💥 UNHANDLED EXCEPTION",
            exc_info=(exc_type, exc_value, exc_tb)
        )
    
    sys.excepthook = exception_handler


if __name__ == "__main__":
    setup_global_exception_handler()
    
    try:
        asyncio.run(main())
    except Exception as e:
        logger.critical(f"💥 Fatal error: {e}", exc_info=True)
        sys.exit(1)
