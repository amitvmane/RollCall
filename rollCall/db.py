"""
Database layer for RollCall bot
Supports both PostgreSQL and SQLite
"""
from __future__ import annotations

import functools
import os
import re
import json
import logging
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Any


def _utcnow_naive():
    """Naive UTC 'now' — direct replacement for the deprecated datetime.utcnow().
    Same value (no tzinfo) so all existing comparisons and stored timestamps
    continue to round-trip identically."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

logging.basicConfig(
    format='%(asctime)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)

# Try PostgreSQL first, fall back to SQLite
try:
    import psycopg2
    # DictCursor, not RealDictCursor: DictRow subclasses list (so row[0]
    # positional access — used throughout this file's `isinstance(row, dict)`
    # dual-branch call sites for the Postgres path — keeps working) while
    # ALSO implementing the mapping protocol (keys/items/values/get), so
    # dict(row) and row["column_name"] both work too. RealDictRow only
    # supports the mapping side, which would break the positional sites.
    from psycopg2.extras import DictCursor
    # ThreadedConnectionPool, not SimpleConnectionPool: SimpleConnectionPool is
    # explicitly not thread-safe, which forced two hot paths (bot-wide /stats
    # and the daily idle-chat sweep) to skip the thread offload on Postgres and
    # block the event loop instead — stalling Telegram polling, the REST API
    # and the scheduler for the duration of a heavy query. Same getconn /
    # putconn / closeall API, so this is a drop-in that lets both backends take
    # the same offloaded path.
    from psycopg2.pool import ThreadedConnectionPool
    HAS_POSTGRES = True
except ImportError:
    HAS_POSTGRES = False

import sqlite3

# Every COMMIT, on any connection, whichever function made it, bumps this —
# services/sync caches each group's fingerprint until something was written.
_write_seq = [0]


def write_seq() -> int:
    return _write_seq[0]


class _CountingSqlite(sqlite3.Connection):
    _changes_seen = 0

    def commit(self):
        super().commit()
        # A commit that changed no row ("the group's name is still the same")
        # is not a write: counting it threw away every group's cached
        # fingerprint on every message in any group.
        if self.total_changes != self._changes_seen:
            self._changes_seen = self.total_changes
            _write_seq[0] += 1


def _counting_pg_connection():
    import psycopg2.extensions as _ext

    class _CountingPg(_ext.connection):
        def commit(self):
            super().commit()
            _write_seq[0] += 1
    return _CountingPg


from config import DATABASE_URL
from exceptions import databaseError

# Replace the default sqlite3 datetime adapter (deprecated as of Python 3.12,
# scheduled for removal). The bot stores naive UTC datetimes; this preserves
# byte-identical "YYYY-MM-DD HH:MM:SS[.ffffff]" output that _parse_db_datetime
# in models.py already reads back. Registered at module import time so every
# sqlite3 connection — including get_connection() — uses the explicit adapter.
def _sqlite_adapt_datetime_iso(val):
    return val.isoformat(" ")


sqlite3.register_adapter(datetime, _sqlite_adapt_datetime_iso)

# Database connection pool/connection
db_pool = None
db_conn = None
db_type = None
_pool_max = 0
_pool_in_use = 0
_pool_high_water = 0  # peak in-use count observed since boot
_pool_saturation_logged_at = 0.0  # for warn throttling
# Allowlists for safe SQL field interpolation
VALID_USER_STAT_FIELDS = {
    'total_in', 'total_out', 'total_maybe', 'total_waiting_to_in',
    'total_rollcalls', 'total_response_seconds', 'best_streak', 'current_streak'
}
VALID_ROLLCALL_STAT_FIELDS = {'total_in', 'total_out', 'total_maybe'}


def get_pool_stats():
    """Return current connection pool stats. None for SQLite (single connection)."""
    if db_type != 'postgresql':
        return None
    return {
        'in_use': _pool_in_use,
        'max': _pool_max,
        'high_water': _pool_high_water,
        'saturated': _pool_in_use >= _pool_max,
    }


def init_db():
    """Initialize database connection and create tables"""
    global db_pool, db_conn, db_type
    
    # Determine database type from URL
    if DATABASE_URL.startswith('postgresql://') or DATABASE_URL.startswith('postgres://'):
        if not HAS_POSTGRES:
            raise ImportError("PostgreSQL URL provided but psycopg2 is not installed. Run: pip install psycopg2-binary")
        db_type = 'postgresql'
        logging.debug("Using PostgreSQL database")
        init_postgresql()
    else:
        db_type = 'sqlite'
        logging.debug("Using SQLite database")
        init_sqlite()
    
    create_tables()
    create_ghost_selections_table()  # For ghost selection crash recovery
    logging.debug("Database initialized successfully")

def init_postgresql():
    """Initialize PostgreSQL connection pool. Pool bounds are tunable via
    DB_POOL_MINCONN / DB_POOL_MAXCONN (defaults 1 / 5)."""
    global db_pool, _pool_max
    try:
        minconn = int(os.environ.get("DB_POOL_MINCONN", "1"))
        maxconn = int(os.environ.get("DB_POOL_MAXCONN", "5"))
    except ValueError:
        minconn, maxconn = 1, 5
    if minconn < 1:
        minconn = 1
    if maxconn < minconn:
        maxconn = minconn
    try:
        # cursor_factory=DictCursor: forwarded by the pool to every
        # psycopg2.connect() call it makes, so every connection it hands out
        # already returns DictRow rows — no per-cursor wiring needed anywhere
        # else in this file. See the import comment above for why DictCursor
        # specifically (not RealDictCursor).
        db_pool = ThreadedConnectionPool(minconn=minconn, maxconn=maxconn, dsn=DATABASE_URL,
                                          cursor_factory=DictCursor,
                                          connection_factory=_counting_pg_connection())
        _pool_max = maxconn
        logging.info(f"PostgreSQL connection pool created (min={minconn}, max={maxconn})")
    except Exception as e:
        logging.exception(f"Failed to create PostgreSQL connection pool: {e}")
        raise

def _enable_wal(conn) -> None:
    """Set WAL mode and log if it didn't actually take (SQLite reports the
    resulting mode, which can silently stay on the default rollback-journal
    mode on some filesystems/locking conditions) — the per-worker-thread
    connections in get_connection() depend on WAL's readers-don't-block-
    writer guarantee actually being active, not just requested."""
    try:
        row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
        mode = row[0] if row else None
        if not mode or str(mode).lower() != "wal":
            logging.warning(f"SQLite journal_mode did not switch to WAL (got: {mode!r})")
    except Exception:
        logging.exception("Failed to set SQLite journal_mode=WAL")


def init_sqlite():
    """Initialize SQLite connection"""
    global db_conn
    # Extract database path from URL
    db_path = DATABASE_URL.replace('sqlite:///', '')
    try:
        db_conn = sqlite3.connect(db_path, check_same_thread=False, factory=_CountingSqlite)
        db_conn.row_factory = sqlite3.Row
        # WAL mode: allows concurrent readers while a writer is mid-transaction
        # (the default rollback-journal mode holds an exclusive lock that
        # blocks all readers) — the actual prerequisite for get_connection()'s
        # per-worker-thread connections below to be useful rather than just
        # serialize behind the main thread anyway. synchronous is deliberately
        # left at its default (FULL), not lowered to NORMAL — see db-phase-2
        # notes: the extra durability trade-off isn't worth it on the same
        # connection as the append-only dues ledger just for write throughput,
        # which isn't what this change is for.
        _enable_wal(db_conn)
        logging.debug(f"SQLite database connected: {db_path}")
    except Exception as e:
        logging.exception(f"Failed to connect to SQLite database: {e}")
        raise

_thread_local = threading.local()

# Backs the two genuinely bot-wide, unscoped-by-design queries
# (services/stats.py:bot_stats, get_idle_chats below) that still do
# full/near-full table scans and would otherwise block the whole bot's
# single event loop for their entire duration. SQLite-only (see
# get_connection() above) — small pool since both callers are rare
# (admin-only /stats bot, once-a-day scheduler digest), not a general
# DB-offload mechanism.
from concurrent.futures import ThreadPoolExecutor  # noqa: E402
_stats_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="dbstats")


def get_connection():
    """Get database connection. Tracks pool usage and throttle-warns once
    every 60s if the PG pool is saturated.

    SQLite: the shared db_conn (check_same_thread=False) is only safe from
    the main thread — that flag just disables sqlite3's own assertion, it
    doesn't make concurrent cross-thread use safe. A worker thread (e.g.
    _stats_executor below) gets its own lazily-opened, thread-local
    connection instead — long-lived for that thread's lifetime, matching
    the main connection's own never-closed lifecycle, not reopened per call.
    """
    global _pool_in_use, _pool_high_water, _pool_saturation_logged_at
    if db_type == 'postgresql':
        if _pool_in_use >= _pool_max:
            now = datetime.now().timestamp()
            if now - _pool_saturation_logged_at > 60:
                _pool_saturation_logged_at = now
                logging.warning(
                    f"PG connection pool saturated ({_pool_in_use}/{_pool_max}) — "
                    f"consider raising DB_POOL_MAXCONN. Peak={_pool_high_water}."
                )
        conn = db_pool.getconn()
        _pool_in_use += 1
        if _pool_in_use > _pool_high_water:
            _pool_high_water = _pool_in_use
        return conn
    if threading.current_thread() is threading.main_thread():
        return db_conn
    path = DATABASE_URL.replace('sqlite:///', '')
    if path == ':memory:':
        # sqlite3.connect(":memory:") always opens a brand-new, isolated
        # database — there's no file to share, so a second connection here
        # would silently see an empty, unrelated database instead of the
        # real one. MEMORY_MODE is dev/test-only, so just reuse db_conn.
        return db_conn
    if not hasattr(_thread_local, "conn"):
        _thread_local.conn = sqlite3.connect(path, check_same_thread=True, factory=_CountingSqlite)
        _thread_local.conn.row_factory = sqlite3.Row
        _enable_wal(_thread_local.conn)
    return _thread_local.conn


def release_connection(conn):
    """Release database connection back to the pool (no-op for SQLite)."""
    global _pool_in_use
    if db_type == 'postgresql':
        db_pool.putconn(conn)
        if _pool_in_use > 0:
            _pool_in_use -= 1



# ── Partner webhook hooks ────────────────────────────────────────────────────
# The five functions every surface writes through (create/end rollcall,
# member entries, dues) report here; services/webhooks.emit only queues an
# outbox row, and only for groups that have a webhook. Never raises: a
# webhook problem must never cost a vote.

# Hooks fire from INSIDE the writer's `with _cursor(commit=True)` block, before
# its commit. Emitting there would open a second write on SQLite while this one
# is uncommitted (a lock wait in the same thread) and could report a change that
# then rolls back. So they queue here, and _cursor flushes the queue once the
# outermost block has committed — or drops it if the block raised.
_hook_state = threading.local()


def _webhook(event: str, **kw) -> None:
    pending = getattr(_hook_state, "pending", None)
    if pending is None:
        pending = _hook_state.pending = []
    pending.append((event, kw))
    if getattr(_hook_state, "depth", 0) == 0:
        _flush_webhooks()


def _flush_webhooks() -> None:
    pending, _hook_state.pending = getattr(_hook_state, "pending", None) or [], []
    for event, kw in pending:
        try:
            from services.webhooks import emit
            emit(event, **kw)
        except Exception:
            logging.exception("webhook hook failed for %s", event)


def _member_ref(user_id) -> dict:
    return ({"user_id": user_id, "guest": False} if isinstance(user_id, int)
            else {"user_id": None, "name": user_id, "guest": True})


def _webhook_rollcall_closed(rollcall_id) -> None:
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(f"SELECT chat_id, title, is_cancelled FROM rollcalls WHERE id = {ph}", (rollcall_id,))
            r = cursor.fetchone()
        if r is None:
            return
        r = dict(r) if isinstance(r, dict) else dict(zip(("chat_id", "title", "is_cancelled"), r))
        _webhook("rollcall.closed", chat_id=r["chat_id"], rollcall_id=rollcall_id,
                 data={"title": r["title"], "cancelled": bool(r["is_cancelled"])})
    except Exception:
        logging.exception("rollcall.closed webhook failed")


def ph() -> str:
    """The SQL placeholder for this database: %s (Postgres) or ? (SQLite).
    The one rule — service modules' _ph() call this instead of each keeping
    its own copy."""
    return "%s" if db_type == "postgresql" else "?"

@contextmanager
def _cursor(commit: bool = False):
    """Yield a cursor with the connection lifecycle handled — replaces the
    get_connection/cursor/try/finally/release_connection boilerplate repeated
    across this module's ~150 functions.

    commit=True commits after the body completes; any exception rolls back
    first. Exceptions ALWAYS propagate to the caller — each function keeps its
    own except clause and its own error convention (raise vs return
    False/None/[]), which this helper deliberately does not unify.

    Note for id-returning mutators: SELECT last_insert_rowid() (connection-
    scoped) and lastval() (PG session-scoped) both work inside the body even
    though the commit now happens after the body instead of before the id
    fetch.
    """
    txn = getattr(_hook_state, "txn", None)     # inside transaction(): its connection, its commit
    conn = txn if txn is not None else get_connection()
    cur = None
    _hook_state.depth = getattr(_hook_state, "depth", 0) + 1
    ok = False
    # Postgres refuses everything after one failed statement until a rollback,
    # and then COMMITS NOTHING without an error. Inside transaction() a step
    # whose failure is caught (the audit log) must undo only itself.
    savepoint = txn is not None and db_type == 'postgresql'
    try:
        cur = conn.cursor()
        if savepoint:
            cur.execute("SAVEPOINT step")
        yield cur
        if savepoint:
            cur.execute("RELEASE SAVEPOINT step")
        if commit and txn is None:
            conn.commit()
        ok = True
    except Exception:
        if commit and txn is None:
            conn.rollback()
        elif savepoint and cur is not None:
            cur.execute("ROLLBACK TO SAVEPOINT step")
        raise
    finally:
        if cur is not None:
            cur.close()
        if db_type == 'postgresql' and txn is None:
            release_connection(conn)
        _hook_state.depth -= 1
        if _hook_state.depth == 0 and getattr(_hook_state, "pending", None):
            if ok:
                _flush_webhooks()        # committed: report it
            else:
                _hook_state.pending = []  # rolled back: it never happened


@contextmanager
def transaction():
    """Several writes that must all happen or none — a penalty is a dues row
    AND a fund row. Every _cursor() opened inside joins it; one commit at the
    end, everything rolled back if the block raises. Nested blocks join the
    outer one. Synchronous code only: never await inside (the connection is
    shared, another task's commit would commit half of this)."""
    if getattr(_hook_state, "txn", None) is not None:
        yield
        return
    conn = get_connection()
    _hook_state.txn = conn
    _hook_state.depth = getattr(_hook_state, "depth", 0) + 1
    ok = False
    try:
        yield
        conn.commit()
        ok = True
    except BaseException:
        conn.rollback()
        raise
    finally:
        _hook_state.txn = None
        _hook_state.depth -= 1
        if db_type == 'postgresql':
            release_connection(conn)
        if _hook_state.depth == 0 and getattr(_hook_state, "pending", None):
            if ok:
                _flush_webhooks()
            else:
                _hook_state.pending = []


def atomic(fn):
    """Run a (synchronous) function inside transaction()."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with transaction():
            return fn(*args, **kwargs)
    return wrapper


def _migrate_push_subscriptions_per_group(conn, cursor) -> None:
    """One push subscription per (browser, group), not one per browser.

    `endpoint` used to be UNIQUE on its own, so a browser could only ever be
    subscribed to ONE group: turning on the bell in group B re-pointed the
    row away from group A, silently, while A's bell still showed ON. The
    installed web app is exactly where one device follows several groups.

    Idempotent and data-preserving: endpoint was unique, so every existing
    row is already unique on (endpoint, group_token) and is copied as-is.
    Safe to run on every boot — it only acts while the old constraint exists.
    """
    if db_type == 'postgresql':
        try:
            # The inline UNIQUE got a generated name; find it by shape
            # (a single-column unique constraint) rather than guessing it.
            cursor.execute("""
                SELECT conname FROM pg_constraint
                WHERE conrelid = 'push_subscriptions'::regclass AND contype = 'u'
                  AND array_length(conkey, 1) = 1
            """)
            for row in cursor.fetchall():
                conname = row[0] if not isinstance(row, dict) else row["conname"]
                cursor.execute(f'ALTER TABLE push_subscriptions DROP CONSTRAINT IF EXISTS "{conname}"')
                logging.info("Migrated push_subscriptions: dropped per-browser constraint %s", conname)
            cursor.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS push_subscriptions_endpoint_group "
                "ON push_subscriptions(endpoint, group_token)"
            )
            conn.commit()
        except Exception:
            logging.exception("Error migrating push_subscriptions to per-group")
            conn.rollback()
        return

    try:
        cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='push_subscriptions'")
        row = cursor.fetchone()
        table_sql = (row[0] if row else '') or ''
        if re.search(r"endpoint\s+TEXT\s+NOT\s+NULL\s+UNIQUE", table_sql, re.IGNORECASE):
            # SQLite can't drop a column constraint — rebuild. A leftover
            # _new table from an interrupted earlier attempt is discarded
            # first so its rows can't be copied in twice.
            cursor.execute("DROP TABLE IF EXISTS push_subscriptions_new")
            cursor.execute("""CREATE TABLE push_subscriptions_new (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                group_token TEXT NOT NULL,
                endpoint    TEXT NOT NULL,
                p256dh      TEXT NOT NULL,
                auth        TEXT NOT NULL,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                active      INTEGER NOT NULL DEFAULT 1,
                tg_user_id  INTEGER DEFAULT NULL,
                -- _reconcile_columns ran first and may have added this; a
                -- rebuild without it would drop it until the next boot.
                guest_name  TEXT DEFAULT NULL
            )""")
            cursor.execute("""INSERT INTO push_subscriptions_new
                    (id, group_token, endpoint, p256dh, auth, created_at, active, tg_user_id)
                SELECT id, group_token, endpoint, p256dh, auth, created_at, active, tg_user_id
                FROM push_subscriptions""")
            cursor.execute("DROP TABLE push_subscriptions")
            cursor.execute("ALTER TABLE push_subscriptions_new RENAME TO push_subscriptions")
            cursor.execute("CREATE INDEX IF NOT EXISTS push_subscriptions_group_token ON push_subscriptions(group_token)")
            conn.commit()
            logging.info("Migrated push_subscriptions: one row per (endpoint, group)")
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS push_subscriptions_endpoint_group "
            "ON push_subscriptions(endpoint, group_token)"
        )
        conn.commit()
    except Exception:
        logging.exception("Error migrating push_subscriptions to per-group")
        conn.rollback()


def create_tables():
    """Create database tables if they don't exist"""
    conn = get_connection()
    cursor = None
    try:
        cursor = conn.cursor()
        
        if db_type == 'postgresql':
            # PostgreSQL table definitions
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS chats (
                    chat_id BIGINT PRIMARY KEY,
                    shh_mode BOOLEAN DEFAULT FALSE,
                    admin_rights BOOLEAN DEFAULT FALSE,
                    timezone VARCHAR(100) DEFAULT 'Asia/Kolkata',
                    absent_limit INTEGER DEFAULT 1,
                    ghost_tracking_enabled BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    group_name TEXT DEFAULT NULL,
                    upi_vpa TEXT DEFAULT NULL,
                    treasury_upi TEXT DEFAULT NULL,
                    dues_round_step INTEGER DEFAULT 10,
                    currency TEXT DEFAULT 'INR',
                    penalty_late_t1 INTEGER DEFAULT 50,
                    penalty_late_t2 INTEGER DEFAULT 75,
                    penalty_late_t3 INTEGER DEFAULT 100,
                    penalty_ditch INTEGER DEFAULT 200,
                    dues_enabled BOOLEAN DEFAULT FALSE
                )
            """)


            cursor.execute("""
                CREATE TABLE IF NOT EXISTS rollcalls (
                    id SERIAL PRIMARY KEY,
                    chat_id BIGINT NOT NULL,
                    title TEXT,
                    in_list_limit INTEGER,
                    reminder_hours INTEGER,
                    finalize_date TIMESTAMP,
                    timezone VARCHAR(100) DEFAULT 'Asia/Kolkata',
                    location TEXT,
                    event_fee TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    is_active BOOLEAN DEFAULT TRUE,
                    ended_at TIMESTAMP,
                    absent_marked BOOLEAN DEFAULT FALSE,
                    panel_msg_id BIGINT DEFAULT NULL,
                    collector_uid BIGINT DEFAULT NULL,
                    collector_name TEXT DEFAULT NULL,
                    collector_paid_ground INTEGER DEFAULT 0,
                    collector_upi TEXT DEFAULT NULL,
                    FOREIGN KEY (chat_id) REFERENCES chats(chat_id) ON DELETE CASCADE
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS proxy_users (
                    id SERIAL PRIMARY KEY,
                    rollcall_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    status VARCHAR(20) NOT NULL,
                    comment TEXT,
                    proxy_owner_id BIGINT,
                    in_pos INTEGER,
                    out_pos INTEGER,
                    wait_pos INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (rollcall_id) REFERENCES rollcalls(id) ON DELETE CASCADE,
                    UNIQUE(rollcall_id, name)
                )
            """)

            
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    rollcall_id INTEGER NOT NULL,
                    user_id BIGINT NOT NULL,
                    first_name TEXT,
                    username TEXT,
                    status VARCHAR(20) NOT NULL,
                    comment TEXT,
                    in_pos INTEGER,
                    out_pos INTEGER,
                    wait_pos INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (rollcall_id) REFERENCES rollcalls(id) ON DELETE CASCADE,
                    UNIQUE(rollcall_id, user_id)
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS user_stats (
                    id SERIAL PRIMARY KEY,
                    chat_id BIGINT NOT NULL,
                    user_id BIGINT NOT NULL,
                    total_in INTEGER DEFAULT 0,
                    total_out INTEGER DEFAULT 0,
                    total_maybe INTEGER DEFAULT 0,
                    total_waiting_to_in INTEGER DEFAULT 0,
                    total_rollcalls INTEGER DEFAULT 0,
                    total_response_seconds BIGINT DEFAULT 0,
                    best_streak INTEGER DEFAULT 0,
                    current_streak INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(chat_id, user_id)
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS rollcall_stats (
                    id SERIAL PRIMARY KEY,
                    rollcall_id INTEGER NOT NULL,
                    total_in INTEGER DEFAULT 0,
                    total_out INTEGER DEFAULT 0,
                    total_maybe INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (rollcall_id) REFERENCES rollcalls(id) ON DELETE CASCADE,
                    UNIQUE(rollcall_id)
                )
           """)

            # proxy_stats — parallel to user_stats but keyed on the proxy's
            # TEXT name rather than an integer user_id. Lets us track streaks
            # and per-proxy aggregates for /sif /sof /smf entries; previously
            # proxies were excluded from streak tracking because user_stats
            # can't accommodate string keys.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS proxy_stats (
                    id SERIAL PRIMARY KEY,
                    chat_id BIGINT NOT NULL,
                    proxy_name TEXT NOT NULL,
                    total_in INTEGER DEFAULT 0,
                    total_out INTEGER DEFAULT 0,
                    total_maybe INTEGER DEFAULT 0,
                    total_rollcalls INTEGER DEFAULT 0,
                    best_streak INTEGER DEFAULT 0,
                    current_streak INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(chat_id, proxy_name)
                )
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS templates (
                id SERIAL PRIMARY KEY,
                chatid BIGINT NOT NULL,
                name TEXT NOT NULL,
                title TEXT,
                inlistlimit INTEGER,
                location TEXT,
                eventfee TEXT,
                offsetdays INTEGER,
                offsethours INTEGER,
                offsetminutes INTEGER,
                event_day TEXT,
                event_time TEXT,
                createdat TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(chatid, name)
            )
            """)

            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_rollcalls_chat_active
                ON rollcalls(chat_id, is_active)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_users_rollcall
                ON users(rollcall_id, status)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_proxy_users_rollcall
                ON proxy_users(rollcall_id, status)
            """)
        else:
            # SQLite table definitions
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS chats (
                    chat_id INTEGER PRIMARY KEY,
                    shh_mode INTEGER DEFAULT 0,
                    admin_rights INTEGER DEFAULT 0,
                    timezone TEXT DEFAULT 'Asia/Kolkata',
                    absent_limit INTEGER DEFAULT 1,
                    ghost_tracking_enabled INTEGER DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    group_name TEXT DEFAULT NULL,
                    upi_vpa TEXT DEFAULT NULL,
                    treasury_upi TEXT DEFAULT NULL,
                    dues_round_step INTEGER DEFAULT 10,
                    currency TEXT DEFAULT 'INR',
                    penalty_late_t1 INTEGER DEFAULT 50,
                    penalty_late_t2 INTEGER DEFAULT 75,
                    penalty_late_t3 INTEGER DEFAULT 100,
                    penalty_ditch INTEGER DEFAULT 200,
                    dues_enabled INTEGER DEFAULT 0
                )
            """)


            cursor.execute("""
                CREATE TABLE IF NOT EXISTS rollcalls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    title TEXT,
                    in_list_limit INTEGER,
                    reminder_hours INTEGER,
                    finalize_date TIMESTAMP,
                    timezone TEXT DEFAULT 'Asia/Kolkata',
                    location TEXT,
                    event_fee TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    is_active INTEGER DEFAULT 1,
                    ended_at TIMESTAMP,
                    absent_marked INTEGER DEFAULT 0,
                    panel_msg_id INTEGER DEFAULT NULL,
                    collector_uid INTEGER DEFAULT NULL,
                    collector_name TEXT DEFAULT NULL,
                    collector_paid_ground INTEGER DEFAULT 0,
                    collector_upi TEXT DEFAULT NULL,
                    FOREIGN KEY (chat_id) REFERENCES chats(chat_id) ON DELETE CASCADE
                )
            """)


            cursor.execute("""
                CREATE TABLE IF NOT EXISTS proxy_users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rollcall_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    comment TEXT,
                    proxy_owner_id INTEGER,
                    in_pos INTEGER,
                    out_pos INTEGER,
                    wait_pos INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (rollcall_id) REFERENCES rollcalls(id) ON DELETE CASCADE,
                    UNIQUE(rollcall_id, name)
                )
            """)
            
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rollcall_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    first_name TEXT,
                    username TEXT,
                    status TEXT NOT NULL,
                    comment TEXT,
                    in_pos INTEGER,
                    out_pos INTEGER,
                    wait_pos INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (rollcall_id) REFERENCES rollcalls(id) ON DELETE CASCADE,
                    UNIQUE(rollcall_id, user_id)
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS user_stats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    total_in INTEGER DEFAULT 0,
                    total_out INTEGER DEFAULT 0,
                    total_maybe INTEGER DEFAULT 0,
                    total_waiting_to_in INTEGER DEFAULT 0,
                    total_rollcalls INTEGER DEFAULT 0,
                    total_response_seconds INTEGER DEFAULT 0,
                    best_streak INTEGER DEFAULT 0,
                    current_streak INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(chat_id, user_id)
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS rollcall_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rollcall_id INTEGER NOT NULL,
                total_in INTEGER DEFAULT 0,
                total_out INTEGER DEFAULT 0,
                total_maybe INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (rollcall_id) REFERENCES rollcalls(id) ON DELETE CASCADE,
                UNIQUE(rollcall_id)
            )
            """)

            # proxy_stats — see PG version above for rationale.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS proxy_stats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    proxy_name TEXT NOT NULL,
                    total_in INTEGER DEFAULT 0,
                    total_out INTEGER DEFAULT 0,
                    total_maybe INTEGER DEFAULT 0,
                    total_rollcalls INTEGER DEFAULT 0,
                    best_streak INTEGER DEFAULT 0,
                    current_streak INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(chat_id, proxy_name)
                )
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chatid INTEGER NOT NULL,
                name TEXT NOT NULL,
                title TEXT,
                inlistlimit INTEGER,
                location TEXT,
                eventfee TEXT,
                offsetdays INTEGER,
                offsethours INTEGER,
                offsetminutes INTEGER,
                event_day TEXT,
                event_time TEXT,
                createdat TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(chatid, name)
            )
            """)

            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_rollcalls_chat_active
                ON rollcalls(chat_id, is_active)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_users_rollcall
                ON users(rollcall_id, status)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_proxy_users_rollcall
                ON proxy_users(rollcall_id, status)
            """)

        # chat_members: one row per real Telegram user seen in a chat.
        # Kept up-to-date on every vote; used by /buzz to know who to ping.
        if db_type == 'postgresql':
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS chat_members (
                    chat_id BIGINT NOT NULL,
                    user_id BIGINT NOT NULL,
                    first_name TEXT,
                    username TEXT,
                    is_active BOOLEAN DEFAULT TRUE,
                    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (chat_id, user_id)
                )
            """)
        else:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS chat_members (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    first_name TEXT,
                    username TEXT,
                    is_active INTEGER DEFAULT 1,
                    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (chat_id, user_id)
                )
            """)

        # Ghost tracking tables
        if db_type == 'postgresql':
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS ghost_records (
                    id SERIAL PRIMARY KEY,
                    chat_id BIGINT NOT NULL,
                    user_id BIGINT NOT NULL DEFAULT -1,
                    proxy_name TEXT,
                    user_name TEXT,
                    ghost_count INTEGER DEFAULT 0,
                    last_ghosted_at TIMESTAMP
                )
            """)
            # Partial unique indexes so ON CONFLICT (col) WHERE ... works correctly
            cursor.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS ghost_records_proxy_unique
                ON ghost_records(chat_id, proxy_name) WHERE proxy_name IS NOT NULL
            """)
            cursor.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS ghost_records_user_unique
                ON ghost_records(chat_id, user_id) WHERE proxy_name IS NULL
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS ghost_events (
                    id SERIAL PRIMARY KEY,
                    rollcall_id INTEGER NOT NULL,
                    chat_id BIGINT NOT NULL,
                    user_id BIGINT,
                    proxy_name TEXT,
                    user_name TEXT,
                    ghosted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (rollcall_id) REFERENCES rollcalls(id) ON DELETE CASCADE
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS late_drops (
                    id SERIAL PRIMARY KEY,
                    rollcall_id INTEGER NOT NULL,
                    chat_id BIGINT NOT NULL,
                    user_id BIGINT NOT NULL,
                    user_name TEXT,
                    minutes_before INTEGER,
                    dropped_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (rollcall_id) REFERENCES rollcalls(id) ON DELETE CASCADE,
                    UNIQUE(rollcall_id, user_id)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS late_arrivals (
                    id SERIAL PRIMARY KEY,
                    rollcall_id INTEGER NOT NULL,
                    chat_id BIGINT NOT NULL,
                    who_key TEXT NOT NULL,
                    user_id BIGINT,
                    proxy_name TEXT,
                    marked_by BIGINT,
                    marked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (rollcall_id) REFERENCES rollcalls(id) ON DELETE CASCADE,
                    UNIQUE(rollcall_id, who_key)
                )
            """)
        else:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS ghost_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL DEFAULT -1,
                    proxy_name TEXT,
                    user_name TEXT,
                    ghost_count INTEGER DEFAULT 0,
                    last_ghosted_at TIMESTAMP
                )
            """)
            # SQLite: use INSERT OR REPLACE to handle duplicates, but first check
            # For proxy users, check by proxy_name; for real users, check by user_id
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS ghost_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rollcall_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER,
                    proxy_name TEXT,
                    user_name TEXT,
                    ghosted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (rollcall_id) REFERENCES rollcalls(id) ON DELETE CASCADE
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS late_drops (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rollcall_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    user_name TEXT,
                    minutes_before INTEGER,
                    dropped_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (rollcall_id) REFERENCES rollcalls(id) ON DELETE CASCADE,
                    UNIQUE(rollcall_id, user_id)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS late_arrivals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rollcall_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    who_key TEXT NOT NULL,
                    user_id INTEGER,
                    proxy_name TEXT,
                    marked_by INTEGER,
                    marked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (rollcall_id) REFERENCES rollcalls(id) ON DELETE CASCADE,
                    UNIQUE(rollcall_id, who_key)
                )
            """)

        # Teams for a rollcall: one row per player on a team. who_key is the
        # player's identity — 'u<user id>' for a member, 'p<lower name>' for a
        # guest — so two members sharing a first name stay two players.
        # Same DDL on both dialects (no surrogate id).
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS rollcall_teams (
                rollcall_id INTEGER NOT NULL,
                who_key TEXT NOT NULL,
                name TEXT,
                team_no INTEGER NOT NULL,
                moved_by TEXT,
                position TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (rollcall_id, who_key),
                FOREIGN KEY (rollcall_id) REFERENCES rollcalls(id) ON DELETE CASCADE
            )
        """)

        # Published team sheets, so a mistaken reshuffle or a prank can be
        # undone by restoring what an admin published (services/teams.py).
        # Kept small on purpose: the newest TEAM_VERSIONS_KEPT per rollcall,
        # deleted when the rollcall ends, and an admin can clear them.
        # sheet = JSON [{who_key, name, team_no, position}]; lineup = the
        # rollcall's lineup JSON at that moment. Same DDL on both dialects.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS rollcall_team_versions (
                rollcall_id INTEGER NOT NULL,
                version_no INTEGER NOT NULL,
                teams_count INTEGER NOT NULL,
                sheet TEXT NOT NULL,
                lineup TEXT,
                published_by TEXT,
                published_by_id BIGINT,
                published_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (rollcall_id, version_no),
                FOREIGN KEY (rollcall_id) REFERENCES rollcalls(id) ON DELETE CASCADE
            )
        """)

        # Identity merge: alias a proxy name to a canonical identity (another
        # proxy name, or a real user) so stats/dues/ghost-tracking treat them
        # as one person. Resolved at read time — never rewrites the historical
        # rows in ghost_records/dues_entries/user_stats/proxy_stats etc.
        #
        # status values (only 'linked' is an actual merge):
        #   linked      — alias resolves to canonical_user_id/canonical_proxy_name
        #   dismissed   — this (alias, candidate) pair was reviewed and rejected,
        #                 so the fuzzy suggestion stops resurfacing
        #   discarded   — invalid/garbage name, hidden from the merge UI entirely
        #   standalone  — a real person with no Telegram account: out of the
        #                 review queue, but still listed and still a valid merge
        #                 target (see discard_identity_name)
        # ── Principals ───────────────────────────────────────────────────
        # An app-local identity, independent of any chat platform. Today every
        # table below keys on a Telegram user id, which means this app cannot
        # authenticate anyone Telegram doesn't know — and a person who arrives
        # via a second platform (or none) has no way to be the same person.
        #
        # A principal is that person. `principal_bindings` maps them to zero or
        # more platform accounts, so linking two accounts is adding a second
        # binding, and a login method with no platform behind it (email magic
        # link) is a principal with none.
        #
        # Deliberately ADDITIVE: the 11 tables keyed on tg_user_id are left
        # exactly as they are. Re-keying them is a large migration on a live
        # database and would be speculative until a second login method
        # actually exists; this gives the stable id to migrate TO, later.
        if db_type == 'postgresql':
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS principals (
                    id SERIAL PRIMARY KEY,
                    display_name TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS principal_bindings (
                    id SERIAL PRIMARY KEY,
                    principal_id INTEGER NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
                    platform TEXT NOT NULL,
                    platform_user_id TEXT NOT NULL,
                    linked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(platform, platform_user_id)
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS principal_bindings_principal_idx
                ON principal_bindings (principal_id)
            """)
        else:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS principals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    display_name TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS principal_bindings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    principal_id INTEGER NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
                    platform TEXT NOT NULL,
                    platform_user_id TEXT NOT NULL,
                    linked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(platform, platform_user_id)
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS principal_bindings_principal_idx
                ON principal_bindings (principal_id)
            """)

        # Email sign-in codes (services/email_auth.py). Single-use, short-lived,
        # stored only as a hash — the code itself exists in the email alone.
        # Epoch-second integers, not TIMESTAMP, so both dialects compare alike.
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS email_login_codes (
                code_hash    TEXT PRIMARY KEY,
                email        TEXT NOT NULL,
                purpose      TEXT NOT NULL,
                tg_user_id   {'BIGINT' if db_type == 'postgresql' else 'INTEGER'} DEFAULT NULL,
                display_name TEXT DEFAULT NULL,
                return_group TEXT DEFAULT NULL,
                created_at   BIGINT NOT NULL,
                expires_at   BIGINT NOT NULL,
                used_at      BIGINT DEFAULT NULL
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS email_login_codes_email_idx
            ON email_login_codes (email, created_at)
        """)
        # Partner webhooks (services/webhooks.py). The secret signs each
        # delivery, so it is kept (shown to the admin once, never again).
        big = 'BIGINT' if db_type == 'postgresql' else 'INTEGER'
        serial = 'SERIAL PRIMARY KEY' if db_type == 'postgresql' else 'INTEGER PRIMARY KEY AUTOINCREMENT'
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS webhook_endpoints (
                id               {serial},
                chat_id          {big} NOT NULL,
                url              TEXT NOT NULL,
                secret           TEXT NOT NULL,
                events           TEXT NOT NULL,
                active           INTEGER NOT NULL DEFAULT 1,
                failures         INTEGER NOT NULL DEFAULT 0,
                created_by       {big},
                created_at       BIGINT NOT NULL,
                last_status      TEXT DEFAULT NULL,
                last_delivery_at BIGINT DEFAULT NULL
            )
        """)
        # Outbox: one row per (event, endpoint). Written in the same moment as
        # the change it reports (cheap, no network); sent and retried later.
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS webhook_deliveries (
                id            {serial},
                endpoint_id   INTEGER NOT NULL,
                event         TEXT NOT NULL,
                payload       TEXT NOT NULL,
                status        TEXT NOT NULL DEFAULT 'pending',
                attempts      INTEGER NOT NULL DEFAULT 0,
                next_attempt  BIGINT NOT NULL,
                last_error    TEXT DEFAULT NULL,
                created_at    BIGINT NOT NULL
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS webhook_deliveries_due
            ON webhook_deliveries (status, next_attempt)
        """)
        # Who was pinged by a buzz/reminder for which rollcall, and whether they
        # answered (services/buzz_mute). Any vote in the chat marks theirs answered.
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS buzz_log (
                chat_id     {big} NOT NULL,
                user_id     {big} NOT NULL,
                rollcall_id INTEGER NOT NULL,
                buzzed_at   BIGINT NOT NULL,
                responded   INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (chat_id, user_id, rollcall_id)
            )
        """)

        # Notification emails for people without Telegram (services/email_notify).
        # Queued where the event happens, sent and retried from the minute tick.
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS email_outbox (
                id            {serial},
                principal_id  INTEGER NOT NULL,
                email         TEXT NOT NULL,
                chat_id       {big},
                tag           TEXT NOT NULL,
                subject       TEXT NOT NULL,
                body          TEXT NOT NULL,
                status        TEXT NOT NULL DEFAULT 'pending',
                attempts      INTEGER NOT NULL DEFAULT 0,
                next_attempt  BIGINT NOT NULL,
                last_error    TEXT DEFAULT NULL,
                created_at    BIGINT NOT NULL
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS email_outbox_due ON email_outbox (status, next_attempt)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS email_outbox_principal ON email_outbox (principal_id, created_at)
        """)

        # Idempotency-Key replays for partner writes (api/partner_gateway.py):
        # a retried POST with the same key gets the first answer back instead
        # of starting a second rollcall. status 0 = still running. Kept 24h.
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS api_idempotency (
                token_hash    TEXT NOT NULL,
                idem_key      TEXT NOT NULL,
                request_hash  TEXT NOT NULL,
                status        INTEGER NOT NULL DEFAULT 0,
                content_type  TEXT DEFAULT NULL,
                response      TEXT DEFAULT NULL,
                created_at    BIGINT NOT NULL,
                PRIMARY KEY (token_hash, idem_key)
            )
        """)

        # Partner API usage per key, hour and endpoint (services/api_usage.py):
        # the Integrations dashboard, /api_usage and a key's own /usage.
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS api_key_usage (
                token_hash    TEXT NOT NULL,
                hour          BIGINT NOT NULL,
                route         TEXT NOT NULL,
                requests      INTEGER NOT NULL DEFAULT 0,
                client_errors INTEGER NOT NULL DEFAULT 0,
                server_errors INTEGER NOT NULL DEFAULT 0,
                rate_limited  INTEGER NOT NULL DEFAULT 0,
                total_ms      BIGINT NOT NULL DEFAULT 0,
                PRIMARY KEY (token_hash, hour, route)
            )
        """)

        # How each group uses the app outside the chat — Mini App, browser,
        # installed app — per day and viewer (services/app_usage.py): group
        # stats, /group_health and the owner's /health. Pruned at 400 days.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS app_usage_daily (
                chat_id  BIGINT NOT NULL,
                day      TEXT NOT NULL,
                surface  TEXT NOT NULL,
                viewer   TEXT NOT NULL,
                opens    INTEGER NOT NULL DEFAULT 0,
                votes    INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (chat_id, day, surface, viewer)
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_app_usage_day ON app_usage_daily(day)")

        # Hourly traffic counters (services/traffic.py): Telegram updates and
        # REST requests, flushed from memory once a minute.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS api_hits (
                hour    BIGINT NOT NULL,
                source  TEXT NOT NULL,
                n       INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (hour, source)
            )
        """)

        # Asking to join a group that approves its members (local_groups).
        # One row per (group, person); status 'pending' or 'denied'.
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS join_requests (
                chat_id      {'BIGINT' if db_type == 'postgresql' else 'INTEGER'} NOT NULL,
                user_id      {'BIGINT' if db_type == 'postgresql' else 'INTEGER'} NOT NULL,
                name         TEXT,
                status       TEXT NOT NULL DEFAULT 'pending',
                requested_at BIGINT NOT NULL,
                PRIMARY KEY (chat_id, user_id)
            )
        """)

        # What two accounts held just before they were merged
        # (services/account_merge): never read by the app, never pruned.
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS account_merges (
                id            {serial},
                from_user_id  {big} NOT NULL,
                into_user_id  {big} NOT NULL,
                merged_at     {big} NOT NULL,
                snapshot      TEXT NOT NULL
            )
        """)

        if db_type == 'postgresql':
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS identity_links (
                    id SERIAL PRIMARY KEY,
                    chat_id BIGINT NOT NULL,
                    alias_proxy_name TEXT NOT NULL,
                    canonical_user_id BIGINT,
                    canonical_proxy_name TEXT,
                    status TEXT NOT NULL DEFAULT 'linked',
                    created_by BIGINT,
                    created_by_name TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS identity_links_alias_linked_unique
                ON identity_links (chat_id, LOWER(alias_proxy_name)) WHERE status = 'linked'
            """)
            cursor.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS identity_links_dismissed_pair_unique
                ON identity_links (chat_id, LOWER(alias_proxy_name),
                                    COALESCE(CAST(canonical_user_id AS TEXT), LOWER(canonical_proxy_name)))
                WHERE status = 'dismissed'
            """)
        else:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS identity_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    alias_proxy_name TEXT NOT NULL,
                    canonical_user_id INTEGER,
                    canonical_proxy_name TEXT,
                    status TEXT NOT NULL DEFAULT 'linked',
                    created_by INTEGER,
                    created_by_name TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS identity_links_alias_linked_unique
                ON identity_links (chat_id, LOWER(alias_proxy_name)) WHERE status = 'linked'
            """)
            cursor.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS identity_links_dismissed_pair_unique
                ON identity_links (chat_id, LOWER(alias_proxy_name),
                                    COALESCE(CAST(canonical_user_id AS TEXT), LOWER(canonical_proxy_name)))
                WHERE status = 'dismissed'
            """)

        # Admin audit log table
        if db_type == 'postgresql':
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS admin_actions (
                    id SERIAL PRIMARY KEY,
                    chat_id BIGINT NOT NULL,
                    admin_id BIGINT NOT NULL,
                    admin_name TEXT,
                    action_type TEXT NOT NULL,
                    target_name TEXT,
                    rollcall_id INTEGER,
                    details TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
        else:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS admin_actions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    admin_id INTEGER NOT NULL,
                    admin_name TEXT,
                    action_type TEXT NOT NULL,
                    target_name TEXT,
                    rollcall_id INTEGER,
                    details TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

        # api_tokens: bearer tokens for REST API auth (PR 3).
        # Only the SHA-256 hash of the token is stored — plaintext is
        # shown to the issuer exactly once at creation and discarded.
        if db_type == 'postgresql':
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS api_tokens (
                    token_hash TEXT PRIMARY KEY,
                    chat_id BIGINT NOT NULL,
                    issued_by_user_id BIGINT,
                    scopes TEXT NOT NULL,
                    label TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP,
                    last_used_at TIMESTAMP,
                    revoked_at TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_api_tokens_chat
                ON api_tokens(chat_id)
            """)
        else:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS api_tokens (
                    token_hash TEXT PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    issued_by_user_id INTEGER,
                    scopes TEXT NOT NULL,
                    label TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP,
                    last_used_at TIMESTAMP,
                    revoked_at TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_api_tokens_chat
                ON api_tokens(chat_id)
            """)

        conn.commit()
        logging.debug("Database tables created successfully")

        # Migrate existing databases to add new columns if needed
        _migrate_schema(conn)

    except Exception as e:
        conn.rollback()
        logging.exception(f"Error creating tables: {e}")
        raise
    finally:
        if cursor is not None:
            cursor.close()
        if db_type == 'postgresql':
            release_connection(conn)


def _migrate_schema(conn):
    """Add new columns to existing tables for databases created before ghost tracking."""
    cursor = conn.cursor()
    try:
        _run_migrations(conn, cursor)
    finally:
        cursor.close()


# Every column that was added to a table AFTER its original CREATE. The
# reconciler adds any that are missing on startup, so a DB created by an older
# build self-heals rather than crashing on "no such column". Each entry is
# (column_name, sqlite_add_ddl, postgres_add_ddl). DDL must be ADD COLUMN-safe:
# constant/NULL defaults only (no CURRENT_TIMESTAMP), which is why created_at/
# updated_at — present since the original schema — are intentionally omitted.
_RECONCILE_COLUMNS = {
    "rollcalls": [
        ("in_list_limit",  "in_list_limit INTEGER",                    "in_list_limit INTEGER"),
        ("reminder_hours", "reminder_hours INTEGER",                   "reminder_hours INTEGER"),
        ("finalize_date",  "finalize_date TIMESTAMP",                  "finalize_date TIMESTAMP"),
        ("timezone",       "timezone TEXT DEFAULT 'Asia/Kolkata'",     "timezone VARCHAR(100) DEFAULT 'Asia/Kolkata'"),
        ("location",       "location TEXT",                            "location TEXT"),
        ("event_fee",      "event_fee TEXT",                           "event_fee TEXT"),
        ("is_active",      "is_active INTEGER DEFAULT 1",              "is_active BOOLEAN DEFAULT TRUE"),
        ("ended_at",       "ended_at TIMESTAMP",                       "ended_at TIMESTAMP"),
        ("absent_marked",  "absent_marked INTEGER DEFAULT 0",         "absent_marked BOOLEAN DEFAULT FALSE"),
        ("panel_msg_id",   "panel_msg_id INTEGER DEFAULT NULL",        "panel_msg_id BIGINT DEFAULT NULL"),
        ("web_token",      "web_token TEXT DEFAULT NULL",              "web_token TEXT DEFAULT NULL"),
        ("is_cancelled",   "is_cancelled INTEGER DEFAULT 0",          "is_cancelled BOOLEAN DEFAULT FALSE"),
        ("collector_uid",  "collector_uid INTEGER DEFAULT NULL",       "collector_uid BIGINT DEFAULT NULL"),
        ("collector_name", "collector_name TEXT DEFAULT NULL",         "collector_name TEXT DEFAULT NULL"),
        ("collector_paid_ground", "collector_paid_ground INTEGER DEFAULT 0", "collector_paid_ground INTEGER DEFAULT 0"),
        ("collector_upi",  "collector_upi TEXT DEFAULT NULL",          "collector_upi TEXT DEFAULT NULL"),
        ("auto_buzz_sent", "auto_buzz_sent INTEGER DEFAULT 0",         "auto_buzz_sent INTEGER DEFAULT 0"),
        ("reminder_before_close_sent", "reminder_before_close_sent INTEGER DEFAULT 0", "reminder_before_close_sent INTEGER DEFAULT 0"),
        ("reminder_after_open_sent",   "reminder_after_open_sent INTEGER DEFAULT 0",   "reminder_after_open_sent INTEGER DEFAULT 0"),
        ("teams_count",        "teams_count INTEGER DEFAULT 0",        "teams_count INTEGER DEFAULT 0"),
        ("teams_locked",       "teams_locked INTEGER DEFAULT 0",       "teams_locked INTEGER DEFAULT 0"),
        ("teams_published_at", "teams_published_at TIMESTAMP",         "teams_published_at TIMESTAMP"),
        # The lineup on the pitch (services/lineup.py): JSON
        # {"side": 7, "formations": {"1": "2-3-1", "2": "3-2-1"}}. NULL = defaults.
        ("lineup",             "lineup TEXT",                          "lineup TEXT"),
        # Last team version number handed out (rollcall_team_versions): only
        # goes up, so clearing the saved versions never re-issues a "v1".
        ("team_version_seq",   "team_version_seq INTEGER DEFAULT 0",   "team_version_seq INTEGER DEFAULT 0"),
    ],
    "chats": [
        # 1 = joining from the group link needs an admin's OK, and web votes
        # come from members only (services/local_groups). INTEGER on both
        # dialects. Off for every existing group; on for new web-only groups.
        ("join_approval",          "join_approval INTEGER DEFAULT 0",          "join_approval INTEGER DEFAULT 0"),
        # Skip members from buzzes/reminders after this many unanswered
        # buzzes in a row (services/buzz_mute). 0 = never skip.
        ("buzz_mute_after",        "buzz_mute_after INTEGER DEFAULT 3",        "buzz_mute_after INTEGER DEFAULT 3"),
        ("shh_mode",               "shh_mode INTEGER DEFAULT 0",               "shh_mode BOOLEAN DEFAULT FALSE"),
        ("admin_rights",           "admin_rights INTEGER DEFAULT 0",           "admin_rights BOOLEAN DEFAULT FALSE"),
        ("timezone",               "timezone TEXT DEFAULT 'Asia/Kolkata'",     "timezone VARCHAR(100) DEFAULT 'Asia/Kolkata'"),
        ("absent_limit",           "absent_limit INTEGER DEFAULT 1",           "absent_limit INTEGER DEFAULT 1"),
        ("ghost_tracking_enabled", "ghost_tracking_enabled INTEGER DEFAULT 1", "ghost_tracking_enabled BOOLEAN DEFAULT TRUE"),
        ("group_web_token",        "group_web_token TEXT DEFAULT NULL",        "group_web_token TEXT DEFAULT NULL"),
        ("group_name",             "group_name TEXT DEFAULT NULL",             "group_name TEXT DEFAULT NULL"),
        ("upi_vpa",                "upi_vpa TEXT DEFAULT NULL",                "upi_vpa TEXT DEFAULT NULL"),
        ("treasury_upi",           "treasury_upi TEXT DEFAULT NULL",           "treasury_upi TEXT DEFAULT NULL"),
        ("dues_round_step",        "dues_round_step INTEGER DEFAULT 10",       "dues_round_step INTEGER DEFAULT 10"),
        # money.py: the group's currency (ISO code). INR = whole rupees, as
        # every amount was before; it can change only while no money is on record.
        ("currency",               "currency TEXT DEFAULT 'INR'",              "currency VARCHAR(8) DEFAULT 'INR'"),
        ("paise",                  "paise INTEGER DEFAULT NULL",               "paise INTEGER DEFAULT NULL"),
        # The post tagging late arrivals and no-shows after the post-game
        # review (services/late_arrivals) is ON for every group; admins can
        # switch it off (/late_tags off) — 1 = off.
        ("late_tags_off",          "late_tags_off INTEGER DEFAULT 0",          "late_tags_off INTEGER DEFAULT 0"),
        ("penalty_late_t1",        "penalty_late_t1 INTEGER DEFAULT 50",       "penalty_late_t1 INTEGER DEFAULT 50"),
        ("penalty_late_t2",        "penalty_late_t2 INTEGER DEFAULT 75",       "penalty_late_t2 INTEGER DEFAULT 75"),
        ("penalty_late_t3",        "penalty_late_t3 INTEGER DEFAULT 100",      "penalty_late_t3 INTEGER DEFAULT 100"),
        ("penalty_ditch",          "penalty_ditch INTEGER DEFAULT 200",        "penalty_ditch INTEGER DEFAULT 200"),
        ("dues_enabled",           "dues_enabled BOOLEAN DEFAULT FALSE",       "dues_enabled INTEGER DEFAULT 0"),
        ("dues_self_paid_mode",    "dues_self_paid_mode TEXT DEFAULT 'auto'",  "dues_self_paid_mode TEXT DEFAULT 'auto'"),
        ("auto_buzz_hours",        "auto_buzz_hours INTEGER DEFAULT 0",        "auto_buzz_hours INTEGER DEFAULT 0"),
        ("reminder_before_close_hours", "reminder_before_close_hours INTEGER DEFAULT 0", "reminder_before_close_hours INTEGER DEFAULT 0"),
        ("reminder_after_open_hours",   "reminder_after_open_hours INTEGER DEFAULT 0",   "reminder_after_open_hours INTEGER DEFAULT 0"),
        ("dues_weekly_nudge",      "dues_weekly_nudge INTEGER DEFAULT 0",      "dues_weekly_nudge INTEGER DEFAULT 0"),
        ("dues_report_enabled",    "dues_report_enabled INTEGER DEFAULT 0",    "dues_report_enabled INTEGER DEFAULT 0"),
        ("last_idle_nudge",        "last_idle_nudge TEXT DEFAULT NULL",        "last_idle_nudge TEXT DEFAULT NULL"),
        ("collector_rotation",     "collector_rotation INTEGER DEFAULT 0",     "collector_rotation INTEGER DEFAULT 0"),
        ("last_collector_uid",     "last_collector_uid INTEGER DEFAULT NULL",  "last_collector_uid BIGINT DEFAULT NULL"),
        ("dues_epoch",             "dues_epoch TEXT DEFAULT NULL",             "dues_epoch TEXT DEFAULT NULL"),
        # Where admin rights come FROM for this chat. 'platform' = ask Telegram
        # (today's only behaviour); 'local' = this app's own web_admins list is
        # the source of truth. Defaulting to 'platform' means adding the column
        # changes nothing until something opts a chat into 'local'.
        ("admin_source",           "admin_source TEXT DEFAULT 'platform'",     "admin_source VARCHAR(16) DEFAULT 'platform'"),
        # Bundled vote notices: while the group is silent (/shh), post one
        # summary of list changes every N hours. 0 = plain silence.
        ("vote_digest_hours",      "vote_digest_hours INTEGER DEFAULT 0",      "vote_digest_hours INTEGER DEFAULT 0"),
        # Rain/forecast heads-up before a game with a location (info only).
        ("weather_alerts",         "weather_alerts INTEGER DEFAULT 0",         "weather_alerts INTEGER DEFAULT 0"),
        # Teams (services/teams.py) are opt-in per group: off until an admin
        # turns them on with /teams on or the web setting.
        ("teams_enabled",          "teams_enabled INTEGER DEFAULT 0",          "teams_enabled INTEGER DEFAULT 0"),
        # The sport the group plays (services/lineup.SPORTS). NULL = none:
        # teams stay a numbered list; 'football' draws them on a pitch.
        ("sport",                  "sport TEXT",                               "sport TEXT"),
    ],
    "rollcall_teams": [
        # A player's spot in their team's formation, "<line>:<index>" (line 0
        # is the keeper). NULL = a sub / not placed yet (services/lineup.py).
        ("position", "position TEXT", "position TEXT"),
    ],
    "users": [
        ("in_pos",   "in_pos INTEGER DEFAULT NULL",   "in_pos INTEGER DEFAULT NULL"),
        ("out_pos",  "out_pos INTEGER DEFAULT NULL",  "out_pos INTEGER DEFAULT NULL"),
        ("wait_pos", "wait_pos INTEGER DEFAULT NULL", "wait_pos INTEGER DEFAULT NULL"),
    ],
    "proxy_users": [
        ("in_pos",         "in_pos INTEGER DEFAULT NULL",         "in_pos INTEGER DEFAULT NULL"),
        ("out_pos",        "out_pos INTEGER DEFAULT NULL",        "out_pos INTEGER DEFAULT NULL"),
        ("wait_pos",       "wait_pos INTEGER DEFAULT NULL",       "wait_pos INTEGER DEFAULT NULL"),
        ("proxy_owner_id", "proxy_owner_id INTEGER DEFAULT NULL", "proxy_owner_id BIGINT DEFAULT NULL"),
    ],
    "templates": [
        ("schedule_day",        "schedule_day TEXT DEFAULT NULL",        "schedule_day TEXT DEFAULT NULL"),
        ("schedule_time",       "schedule_time TEXT DEFAULT NULL",       "schedule_time TEXT DEFAULT NULL"),
        ("schedule_enabled",    "schedule_enabled TEXT DEFAULT 0",       "schedule_enabled BOOLEAN DEFAULT FALSE"),
        ("last_scheduled_date", "last_scheduled_date TEXT DEFAULT NULL", "last_scheduled_date TEXT DEFAULT NULL"),
        ("recurrence_type",     "recurrence_type TEXT DEFAULT 'weekly'", "recurrence_type TEXT DEFAULT 'weekly'"),
        ("schedule_expires_at", "schedule_expires_at TEXT DEFAULT NULL", "schedule_expires_at TEXT DEFAULT NULL"),
    ],
    # An admin's name for a member in this group (services/rename): first_name
    # is always the one to show, tg_name the account's own while renamed.
    "chat_members": [
        ("custom_name", "custom_name TEXT DEFAULT NULL", "custom_name TEXT DEFAULT NULL"),
        ("tg_name", "tg_name TEXT DEFAULT NULL", "tg_name TEXT DEFAULT NULL"),
    ],
    # 1 = this guest was renamed (services/rename), not merged by hand: the
    # old name, typed again, means the new one.
    "identity_links": [
        ("renamed", "renamed INTEGER DEFAULT 0", "renamed INTEGER DEFAULT 0"),
    ],
    "ghost_events": [
        ("proxy_name", "proxy_name TEXT", "proxy_name TEXT"),
    ],
    # Set when an email-only account is merged into a Telegram member
    # (services/account_merge.py); its old identity tokens then verify as them.
    "principals": [
        ("merged_into_user_id", "merged_into_user_id INTEGER DEFAULT NULL",
         "merged_into_user_id BIGINT DEFAULT NULL"),
        # Account settings (services/account.py, services/email_notify.py):
        # when notification emails go out ('auto' = only without web push in
        # that group, 'always', 'off'); identity tokens issued before
        # tokens_valid_after are refused ("sign out everywhere"); deleted_at
        # marks an account its owner deleted.
        ("email_notify", "email_notify TEXT DEFAULT 'auto'", "email_notify TEXT DEFAULT 'auto'"),
        ("tokens_valid_after", "tokens_valid_after INTEGER DEFAULT NULL", "tokens_valid_after BIGINT DEFAULT NULL"),
        ("deleted_at", "deleted_at INTEGER DEFAULT NULL", "deleted_at BIGINT DEFAULT NULL"),
    ],
    "push_subscriptions": [
        ("tg_user_id", "tg_user_id INTEGER DEFAULT NULL", "tg_user_id BIGINT DEFAULT NULL"),
        # The name a guest (no Telegram) votes under on this browser, so a
        # per-person push — "you're IN from the waitlist" — can reach them.
        # Matched only on rows with no tg_user_id; see services.push.notify_users.
        ("guest_name", "guest_name TEXT DEFAULT NULL", "guest_name TEXT DEFAULT NULL"),
    ],
    "web_verify_tokens": [
        ("tg_username", "tg_username TEXT DEFAULT NULL", "tg_username TEXT DEFAULT NULL"),
        # The email account asking to be joined to whoever approves the code
        # (services/email_auth.start_connect); NULL = an ordinary sign-in.
        ("merge_from_uid", "merge_from_uid INTEGER DEFAULT NULL", "merge_from_uid BIGINT DEFAULT NULL"),
    ],
    # 1 = a partner app key made from the web page (services/partner_api):
    # may vote on behalf of members, unlike a member's own Mini App token.
    "api_tokens": [
        ("app_key", "app_key INTEGER DEFAULT 0", "app_key INTEGER DEFAULT 0"),
        # The agreement an app key was issued under (services/partner_api):
        # who the partner is, who to call, the off-platform agreement's
        # reference, and the addresses the key may be used from (comma-
        # separated CIDRs; empty = anywhere). expiry_notice = the last
        # "expires in N days" warning sent (14, 3), so each goes once.
        ("partner", "partner TEXT DEFAULT NULL", "partner TEXT DEFAULT NULL"),
        ("contact", "contact TEXT DEFAULT NULL", "contact TEXT DEFAULT NULL"),
        ("agreement_ref", "agreement_ref TEXT DEFAULT NULL", "agreement_ref TEXT DEFAULT NULL"),
        ("allowed_ips", "allowed_ips TEXT DEFAULT NULL", "allowed_ips TEXT DEFAULT NULL"),
        ("last_used_ip", "last_used_ip TEXT DEFAULT NULL", "last_used_ip TEXT DEFAULT NULL"),
        ("expiry_notice", "expiry_notice INTEGER DEFAULT NULL", "expiry_notice INTEGER DEFAULT NULL"),
        ("rotated_to", "rotated_to TEXT DEFAULT NULL", "rotated_to TEXT DEFAULT NULL"),
    ],
    "penalty_tiers": [
        ("late_minutes_threshold", "late_minutes_threshold INTEGER DEFAULT NULL", "late_minutes_threshold INTEGER DEFAULT NULL"),
        ("is_ditch",               "is_ditch INTEGER DEFAULT 0",                  "is_ditch INTEGER DEFAULT 0"),
        ("paise", "paise INTEGER DEFAULT NULL", "paise INTEGER DEFAULT NULL"),
    ],
    # 1 = this row's amounts are paise (or another currency's cents); NULL in
    # a ₹ group = whole rupees, from before 2026-12-27. See money.py.
    "dues_entries": [("paise", "paise INTEGER DEFAULT NULL", "paise INTEGER DEFAULT NULL")],
    "fund_transactions": [("paise", "paise INTEGER DEFAULT NULL", "paise INTEGER DEFAULT NULL")],
    "game_closures": [("paise", "paise INTEGER DEFAULT NULL", "paise INTEGER DEFAULT NULL")],
    # Every grant is equal today — there is no owner. This adds the distinction
    # without acting on it: existing rows default to 'admin', and the backfill
    # below promotes each chat's earliest grant to 'owner' so no group ends up
    # ownerless.
    "web_admins": [
        ("role", "role TEXT DEFAULT 'admin'", "role VARCHAR(16) DEFAULT 'admin'"),
    ],
}


def _existing_columns(cursor, table):
    """Return the set of column names currently on `table` (empty if absent)."""
    try:
        if db_type == 'postgresql':
            cursor.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = %s",
                (table,),
            )
            return {r[0] if not isinstance(r, dict) else r["column_name"] for r in cursor.fetchall()}
        cursor.execute(f"PRAGMA table_info({table})")
        return {r[1] for r in cursor.fetchall()}
    except Exception:
        return set()


def _table_definitely_absent(cursor, table) -> bool:
    """True only when the database positively reports `table` doesn't exist.

    Any error answers False ("might exist"), unlike _existing_columns, which
    folds errors into "absent". For a guard in front of a standing repair,
    that difference is the whole point: an unsure probe must let the repair
    run, not quietly skip it forever.
    """
    try:
        if db_type == 'postgresql':
            cursor.execute("SELECT to_regclass(%s)", (table,))
            row = cursor.fetchone()
            value = row[0] if row is not None and not isinstance(row, dict) else (row or {}).get("to_regclass")
            return value is None
        cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,))
        return cursor.fetchone() is None
    except Exception:
        return False


def _reconcile_columns(conn, cursor):
    """Add any expected column that is missing from a table.

    Covers databases created by older builds where a column exists in the
    current CREATE TABLE but was never backfilled by a migration (e.g.
    rollcalls.absent_marked). Idempotent — existing columns are skipped, so it
    is safe to run alongside the explicit migrations below.
    """
    for table, columns in _RECONCILE_COLUMNS.items():
        existing = _existing_columns(cursor, table)
        if not existing:
            continue  # table itself doesn't exist yet — create_tables handles that
        for name, sqlite_ddl, pg_ddl in columns:
            if name in existing:
                continue
            ddl = pg_ddl if db_type == 'postgresql' else sqlite_ddl
            try:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
                conn.commit()
                logging.warning(f"Schema reconcile: added missing column {table}.{name}")
            except Exception as e:
                conn.rollback()
                logging.exception(f"Schema reconcile: could not add {table}.{name}: {e}")


def _start_paise(cursor, chat_id: int = None) -> None:
    """Groups not yet counting in paise start to: one flag, and the rounding
    step in the new unit. No ledger row is touched (money.py). A step still at
    the default ₹10, or at ₹1, becomes exact; any other choice is kept."""
    import money
    if not money.EXACT:
        return
    inr = "COALESCE(currency, 'INR') = 'INR'"
    sql = (f"UPDATE chats SET paise = 1, dues_round_step = CASE WHEN {inr} THEN "
           "CASE WHEN COALESCE(dues_round_step, 10) IN (1, 10) THEN 1 ELSE dues_round_step * 100 END "
           "ELSE dues_round_step END WHERE paise IS NULL")
    if chat_id is None:
        cursor.execute(sql)
    else:
        cursor.execute(f"{sql} AND chat_id = {'%s' if db_type == 'postgresql' else '?'}", (chat_id,))


def _run_migrations(conn, cursor):

    # Reconcile any columns missing on databases created by older builds. Runs
    # first so the rest of startup can rely on the full schema being present.
    _reconcile_columns(conn, cursor)
    _start_paise(cursor)
    conn.commit()

    # Backfill schedule_expires_at for templates whose recurring schedule was
    # enabled before this column existed — defaults to one year out so an
    # old schedule doesn't suddenly stop (or, worse, was never going to
    # expire at all). Every schedule created/edited going forward always
    # gets an explicit expiry from services.templates.set_schedule, so this
    # only ever touches genuinely pre-existing rows; safe to run on every
    # startup since it's scoped to NULL rows.
    try:
        ph = "%s" if db_type == "postgresql" else "?"
        # schedule_enabled's stored representation varies (1/"1"/True depending
        # on DB type and migration path — see _serialize_template's own note)
        # so match the same broad truthy check rather than a literal TRUE/1
        # comparison that could silently miss rows.
        cursor.execute(
            f"UPDATE templates SET schedule_expires_at = {ph} "
            f"WHERE schedule_expires_at IS NULL AND schedule_enabled IS NOT NULL "
            f"AND CAST(schedule_enabled AS TEXT) NOT IN ('0', 'False', 'false', 'None', '')",
            ((datetime.now() + timedelta(days=365)).strftime("%Y-%m-%d"),),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        logging.exception("Schema reconcile: could not backfill templates.schedule_expires_at")

    # One owner per chat. Every existing grant is 'admin' after the reconcile
    # above, which would leave every group ownerless — and "only owners can
    # promote" then locks everyone out of ever creating one. Promote the
    # earliest grant in each chat (the person who first ran /weblink, which in
    # practice is whoever set the group up). Scoped to chats with no owner, so
    # it is idempotent and never demotes or overrides a real decision.
    #
    # DO NOT DELETE THIS AS A SPENT MIGRATION. It runs on every boot, and that
    # is load-bearing: it is the only thing that repairs a chat which has
    # reached zero owners by any route, and an ownerless chat cannot be fixed
    # from inside the app because only owners may promote. It reads like a
    # one-time backfill and is really a standing repair.
    #
    # Skipped (not attempted-and-caught) when web_admins doesn't exist yet: on
    # a fresh database this runs before the CREATE further down, and an empty
    # table has nobody to promote anyway. Attempting it logged a full ERROR
    # traceback — and a Sentry event — on every first boot and on EVERY boot
    # under MEMORY_MODE, training anyone reading the logs to ignore this line.
    # _table_definitely_absent (not _existing_columns, which reads any error as
    # "absent") so a failed probe still attempts the repair rather than
    # silently skipping it.
    if not _table_definitely_absent(cursor, "web_admins"):
        try:
            cursor.execute(
                """SELECT chat_id, MIN(id) AS first_id FROM web_admins
                   WHERE chat_id NOT IN (SELECT chat_id FROM web_admins WHERE role = 'owner')
                   GROUP BY chat_id"""
            )
            rows = cursor.fetchall()
            ph = "%s" if db_type == "postgresql" else "?"
            for r in rows:
                first_id = r["first_id"] if isinstance(r, dict) else r[1]
                cursor.execute(f"UPDATE web_admins SET role = 'owner' WHERE id = {ph}", (first_id,))
            if rows:
                conn.commit()
                logging.warning("Schema reconcile: promoted %d chat(s) earliest web admin to owner", len(rows))
        except Exception:
            conn.rollback()
            logging.exception("Schema reconcile: could not backfill web_admins.role")

    # Add ghost_tracking_enabled to chats (may not exist in older deployments)
    if db_type == 'postgresql':
        try:
            cursor.execute("ALTER TABLE chats ADD COLUMN IF NOT EXISTS ghost_tracking_enabled BOOLEAN DEFAULT TRUE")
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute("ALTER TABLE chats ADD COLUMN ghost_tracking_enabled INTEGER DEFAULT 1")
            conn.commit()
        except Exception:
            conn.rollback()  # column already exists — safe to ignore

    # Add missing columns
    if db_type == 'postgresql':
        try:
            cursor.execute("ALTER TABLE ghost_events ADD COLUMN IF NOT EXISTS proxy_name TEXT")
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute("ALTER TABLE ghost_events ADD COLUMN proxy_name TEXT")
            conn.commit()
        except Exception:
            conn.rollback()

    # For SQLite, drop the unique constraint on ghost_records that causes issues with proxy users.
    # Guard: only run if the table still has a UNIQUE constraint (i.e. hasn't been migrated yet).
    if db_type == 'sqlite':
        try:
            cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='ghost_records'")
            row = cursor.fetchone()
            table_sql = (row[0] if row else '') or ''
            if 'UNIQUE' in table_sql.upper():
                cursor.execute("""CREATE TABLE IF NOT EXISTS ghost_records_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL DEFAULT -1,
                    proxy_name TEXT,
                    user_name TEXT,
                    ghost_count INTEGER DEFAULT 0,
                    last_ghosted_at TIMESTAMP
                )""")
                cursor.execute("""INSERT INTO ghost_records_new (chat_id, user_id, proxy_name, user_name, ghost_count, last_ghosted_at)
                    SELECT chat_id, COALESCE(user_id, -1), proxy_name, user_name, ghost_count, last_ghosted_at
                    FROM ghost_records""")
                cursor.execute("DROP TABLE ghost_records")
                cursor.execute("ALTER TABLE ghost_records_new RENAME TO ghost_records")
                conn.commit()
                logging.info("Migrated ghost_records: removed UNIQUE constraint on user_id")
        except Exception as e:
            logging.exception(f"Error migrating ghost_records: {e}")
            conn.rollback()

    # Add schedule columns to templates (new feature — safe to run repeatedly)
    if db_type == 'postgresql':
        for col_ddl in [
            "ADD COLUMN IF NOT EXISTS schedule_day TEXT DEFAULT NULL",
            "ADD COLUMN IF NOT EXISTS schedule_time TEXT DEFAULT NULL",
            "ADD COLUMN IF NOT EXISTS schedule_enabled BOOLEAN DEFAULT FALSE",
            "ADD COLUMN IF NOT EXISTS last_scheduled_date TEXT DEFAULT NULL",
        ]:
            try:
                cursor.execute(f"ALTER TABLE templates {col_ddl}")
                conn.commit()
            except Exception:
                conn.rollback()
    else:
        for col, defval in [
            ("schedule_day", "NULL"),
            ("schedule_time", "NULL"),
            ("schedule_enabled", "0"),
            ("last_scheduled_date", "NULL"),
        ]:
            try:
                cursor.execute(f"ALTER TABLE templates ADD COLUMN {col} TEXT DEFAULT {defval}")
                conn.commit()
            except Exception:
                conn.rollback()  # column already exists — safe to ignore

    # Add recurrence_type to templates
    if db_type == 'postgresql':
        try:
            cursor.execute("ALTER TABLE templates ADD COLUMN IF NOT EXISTS recurrence_type TEXT DEFAULT 'weekly'")
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute("ALTER TABLE templates ADD COLUMN recurrence_type TEXT DEFAULT 'weekly'")
            conn.commit()
        except Exception:
            conn.rollback()

    # Add panel_msg_id to rollcalls for cross-restart panel recovery
    if db_type == 'postgresql':
        try:
            cursor.execute("ALTER TABLE rollcalls ADD COLUMN IF NOT EXISTS panel_msg_id BIGINT DEFAULT NULL")
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute("ALTER TABLE rollcalls ADD COLUMN panel_msg_id INTEGER DEFAULT NULL")
            conn.commit()
        except Exception:
            conn.rollback()  # column already exists — safe to ignore

    # Ensure admin_actions table exists (for databases created before this feature)
    if db_type == 'postgresql':
        try:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS admin_actions (
                    id SERIAL PRIMARY KEY,
                    chat_id BIGINT NOT NULL,
                    admin_id BIGINT NOT NULL,
                    admin_name TEXT,
                    action_type TEXT NOT NULL,
                    target_name TEXT,
                    rollcall_id INTEGER,
                    details TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS admin_actions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    admin_id INTEGER NOT NULL,
                    admin_name TEXT,
                    action_type TEXT NOT NULL,
                    target_name TEXT,
                    rollcall_id INTEGER,
                    details TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.commit()
        except Exception:
            conn.rollback()

    # Add in_pos/out_pos/wait_pos to users and proxy_users (added for join-order preservation)
    # Add proxy_owner_id to proxy_users (added for proxy ownership tracking)
    for tbl in ("users", "proxy_users"):
        if db_type == 'postgresql':
            for col in ("in_pos", "out_pos", "wait_pos"):
                try:
                    cursor.execute(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} INTEGER DEFAULT NULL")
                    conn.commit()
                except Exception:
                    conn.rollback()
        else:
            for col in ("in_pos", "out_pos", "wait_pos"):
                try:
                    cursor.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} INTEGER DEFAULT NULL")
                    conn.commit()
                except Exception:
                    conn.rollback()  # column already exists — safe to ignore

    if db_type == 'postgresql':
        try:
            cursor.execute("ALTER TABLE proxy_users ADD COLUMN IF NOT EXISTS proxy_owner_id BIGINT DEFAULT NULL")
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute("ALTER TABLE proxy_users ADD COLUMN proxy_owner_id INTEGER DEFAULT NULL")
            conn.commit()
        except Exception:
            conn.rollback()  # column already exists — safe to ignore

    # Add web_token to rollcalls for magic-link web voting
    if db_type == 'postgresql':
        try:
            cursor.execute("ALTER TABLE rollcalls ADD COLUMN IF NOT EXISTS web_token TEXT DEFAULT NULL")
            conn.commit()
        except Exception:
            conn.rollback()
        try:
            cursor.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS rollcalls_web_token_unique ON rollcalls(web_token) WHERE web_token IS NOT NULL"
            )
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute("ALTER TABLE rollcalls ADD COLUMN web_token TEXT DEFAULT NULL")
            conn.commit()
        except Exception:
            conn.rollback()  # column already exists — safe to ignore

    # Add group_web_token to chats for permanent per-group bookmarkable URL
    if db_type == 'postgresql':
        try:
            cursor.execute("ALTER TABLE chats ADD COLUMN IF NOT EXISTS group_web_token TEXT DEFAULT NULL")
            conn.commit()
        except Exception:
            conn.rollback()
        try:
            cursor.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS chats_group_web_token_unique ON chats(group_web_token) WHERE group_web_token IS NOT NULL"
            )
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute("ALTER TABLE chats ADD COLUMN group_web_token TEXT DEFAULT NULL")
            conn.commit()
        except Exception:
            conn.rollback()  # column already exists — safe to ignore

    # PostgreSQL: replace COALESCE expression constraint on ghost_records with partial unique indexes
    # (the expression constraint caused ON CONFLICT clauses to fail at runtime)
    if db_type == 'postgresql':
        try:
            cursor.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS ghost_records_proxy_unique
                ON ghost_records(chat_id, proxy_name) WHERE proxy_name IS NOT NULL
            """)
            conn.commit()
        except Exception:
            conn.rollback()
        try:
            cursor.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS ghost_records_user_unique
                ON ghost_records(chat_id, user_id) WHERE proxy_name IS NULL
            """)
            conn.commit()
        except Exception:
            conn.rollback()
        # Drop old COALESCE expression constraint if it still exists
        try:
            cursor.execute("""
                SELECT conname FROM pg_constraint
                WHERE conrelid = 'ghost_records'::regclass AND contype = 'u'
                AND conname LIKE '%coalesce%'
            """)
            rows = cursor.fetchall()
            for row in rows:
                conname = row[0] if not isinstance(row, dict) else row["conname"]
                cursor.execute(f"ALTER TABLE ghost_records DROP CONSTRAINT IF EXISTS {conname}")
            conn.commit()
        except Exception:
            conn.rollback()

    # Add group_name column for capturing Telegram chat titles
    if db_type == 'postgresql':
        try:
            cursor.execute("ALTER TABLE chats ADD COLUMN IF NOT EXISTS group_name TEXT DEFAULT NULL")
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute("ALTER TABLE chats ADD COLUMN group_name TEXT DEFAULT NULL")
            conn.commit()
        except Exception:
            conn.rollback()  # column already exists — safe to ignore

    # web_view_stats — persistent total page-view counter per group token
    if db_type == 'postgresql':
        try:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS web_view_stats (
                    group_token TEXT PRIMARY KEY,
                    view_count  BIGINT NOT NULL DEFAULT 0,
                    last_viewed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS web_view_stats (
                    group_token TEXT PRIMARY KEY,
                    view_count  INTEGER NOT NULL DEFAULT 0,
                    last_viewed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.commit()
        except Exception:
            conn.rollback()

    # system_config — arbitrary key/value store (VAPID keys etc.)
    try:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS system_config (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()
    except Exception:
        conn.rollback()

    # push_subscriptions — web-push subscriber endpoints per group
    try:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                group_token TEXT NOT NULL,
                endpoint   TEXT NOT NULL,
                p256dh     TEXT NOT NULL,
                auth       TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                active     INTEGER NOT NULL DEFAULT 1
            )
        """ if db_type != 'postgresql' else """
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id         SERIAL PRIMARY KEY,
                group_token TEXT NOT NULL,
                endpoint   TEXT NOT NULL,
                p256dh     TEXT NOT NULL,
                auth       TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                active     BOOLEAN NOT NULL DEFAULT TRUE
            )
        """)
        conn.commit()
    except Exception:
        conn.rollback()
    try:
        idx = "CREATE INDEX IF NOT EXISTS push_subscriptions_group_token ON push_subscriptions(group_token)"
        cursor.execute(idx)
        conn.commit()
    except Exception:
        conn.rollback()

    # tg_user_id on push_subscriptions — links a verified Telegram identity to a push endpoint
    if db_type == 'postgresql':
        try:
            cursor.execute("ALTER TABLE push_subscriptions ADD COLUMN IF NOT EXISTS tg_user_id BIGINT DEFAULT NULL")
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute("ALTER TABLE push_subscriptions ADD COLUMN tg_user_id INTEGER DEFAULT NULL")
            conn.commit()
        except Exception:
            conn.rollback()  # column already exists — safe to ignore

    _migrate_push_subscriptions_per_group(conn, cursor)

    # web_admins — Telegram users granted web-admin rights for a chat (cached from /weblink caller)
    try:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS web_admins (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id     INTEGER NOT NULL,
                tg_user_id  INTEGER NOT NULL,
                tg_name     TEXT,
                added_at    TEXT DEFAULT (datetime('now')),
                UNIQUE(chat_id, tg_user_id)
            )
        """ if db_type != 'postgresql' else """
            CREATE TABLE IF NOT EXISTS web_admins (
                id          SERIAL PRIMARY KEY,
                chat_id     BIGINT NOT NULL,
                tg_user_id  BIGINT NOT NULL,
                tg_name     TEXT,
                added_at    TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE(chat_id, tg_user_id)
            )
        """)
        conn.commit()
    except Exception:
        conn.rollback()
    try:
        cursor.execute("CREATE INDEX IF NOT EXISTS web_admins_chat ON web_admins(chat_id)")
        conn.commit()
    except Exception:
        conn.rollback()

    # web_verify_tokens — one-time codes for the Telegram deep-link identity bridge
    try:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS web_verify_tokens (
                code         TEXT PRIMARY KEY,
                tg_user_id   INTEGER DEFAULT NULL,
                tg_name      TEXT DEFAULT NULL,
                tg_username  TEXT DEFAULT NULL,
                expires_at   TEXT NOT NULL,
                used_at      TEXT DEFAULT NULL,
                created_at   TEXT DEFAULT (datetime('now'))
            )
        """ if db_type != 'postgresql' else """
            CREATE TABLE IF NOT EXISTS web_verify_tokens (
                code         TEXT PRIMARY KEY,
                tg_user_id   BIGINT DEFAULT NULL,
                tg_name      TEXT DEFAULT NULL,
                tg_username  TEXT DEFAULT NULL,
                expires_at   TIMESTAMPTZ NOT NULL,
                used_at      TIMESTAMPTZ DEFAULT NULL,
                created_at   TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        conn.commit()
    except Exception:
        conn.rollback()

    # Migrate existing web_verify_tokens tables that predate tg_username column
    try:
        if db_type == 'postgresql':
            cursor.execute(
                "ALTER TABLE web_verify_tokens ADD COLUMN IF NOT EXISTS tg_username TEXT DEFAULT NULL"
            )
        else:
            cursor.execute("ALTER TABLE web_verify_tokens ADD COLUMN tg_username TEXT DEFAULT NULL")
        conn.commit()
    except Exception:
        conn.rollback()  # column already exists — safe to ignore

    # member_login_tokens — persistent personal login codes (/mytoken).
    # One active code per user, stored as a SHA-256 hash: redeeming it on the
    # web maps to the tg_user_id and mints the same signed id_token the
    # deep-link / Login Widget flows issue. Telegram-independent self-serve.
    try:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS member_login_tokens (
                user_id      INTEGER PRIMARY KEY,
                token_hash   TEXT NOT NULL UNIQUE,
                first_name   TEXT DEFAULT NULL,
                username     TEXT DEFAULT NULL,
                created_at   TEXT DEFAULT (datetime('now')),
                last_used_at TEXT DEFAULT NULL
            )
        """ if db_type != 'postgresql' else """
            CREATE TABLE IF NOT EXISTS member_login_tokens (
                user_id      BIGINT PRIMARY KEY,
                token_hash   TEXT NOT NULL UNIQUE,
                first_name   TEXT DEFAULT NULL,
                username     TEXT DEFAULT NULL,
                created_at   TIMESTAMPTZ DEFAULT NOW(),
                last_used_at TIMESTAMPTZ DEFAULT NULL
            )
        """)
        conn.commit()
    except Exception:
        conn.rollback()

    # scheduled_rollcalls — one-shot web-scheduled rollcalls (fire at a specific datetime)
    if db_type == 'postgresql':
        try:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS scheduled_rollcalls (
                    id              SERIAL PRIMARY KEY,
                    chat_id         BIGINT NOT NULL,
                    title           TEXT NOT NULL,
                    scheduled_at    TEXT NOT NULL,
                    created_by_uid  BIGINT NOT NULL,
                    created_by_name TEXT NOT NULL,
                    is_fired        BOOLEAN NOT NULL DEFAULT FALSE,
                    fired_at        TEXT DEFAULT NULL,
                    created_at      TEXT NOT NULL
                )
            """)
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS scheduled_rollcalls (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id         INTEGER NOT NULL,
                    title           TEXT NOT NULL,
                    scheduled_at    TEXT NOT NULL,
                    created_by_uid  INTEGER NOT NULL,
                    created_by_name TEXT NOT NULL,
                    is_fired        INTEGER NOT NULL DEFAULT 0,
                    fired_at        TEXT DEFAULT NULL,
                    created_at      TEXT NOT NULL
                )
            """)
            conn.commit()
        except Exception:
            conn.rollback()


    # ── Dues & Treasury tables ────────────────────────────────────────────────
    # game_closures: one row per financially closed game. UNIQUE(rollcall_id)
    # is the double-close guard. dues_entries / fund_transactions are
    # APPEND-ONLY ledgers — corrections are compensating entries, never
    # UPDATE/DELETE, so the full money history is always reconstructable.
    if db_type == 'postgresql':
        try:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS game_closures (
                    id              SERIAL PRIMARY KEY,
                    chat_id         BIGINT NOT NULL,
                    rollcall_id     INTEGER NOT NULL UNIQUE,
                    title           TEXT,
                    ground_cost     INTEGER NOT NULL,
                    in_count        INTEGER NOT NULL,
                    subsidy         INTEGER NOT NULL DEFAULT 0,
                    per_head        INTEGER NOT NULL,
                    rounding_step   INTEGER NOT NULL,
                    remainder       INTEGER NOT NULL DEFAULT 0,
                    collector_uid   BIGINT DEFAULT NULL,
                    collector_name  TEXT DEFAULT NULL,
                    collector_paid_ground INTEGER DEFAULT 0,
                    collector_upi   TEXT DEFAULT NULL,
                    group_upi       TEXT DEFAULT NULL,
                    closed_by_uid   BIGINT NOT NULL,
                    closed_by_name  TEXT NOT NULL,
                    created_at      TEXT NOT NULL
                )
            """)
            conn.commit()
        except Exception:
            conn.rollback()
        try:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS dues_entries (
                    id              SERIAL PRIMARY KEY,
                    chat_id         BIGINT NOT NULL,
                    rollcall_id     INTEGER DEFAULT NULL,
                    user_id         BIGINT DEFAULT NULL,
                    member_name     TEXT NOT NULL,
                    entry_type      TEXT NOT NULL,
                    amount          INTEGER NOT NULL,
                    memo            TEXT DEFAULT NULL,
                    created_by_uid  BIGINT NOT NULL,
                    created_by_name TEXT NOT NULL,
                    created_at      TEXT NOT NULL
                )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_dues_entries_chat ON dues_entries(chat_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_dues_entries_rollcall ON dues_entries(rollcall_id)")
            conn.commit()
        except Exception:
            conn.rollback()
        try:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS fund_transactions (
                    id              SERIAL PRIMARY KEY,
                    chat_id         BIGINT NOT NULL,
                    rollcall_id     INTEGER DEFAULT NULL,
                    txn_type        TEXT NOT NULL,
                    amount          INTEGER NOT NULL,
                    description     TEXT DEFAULT NULL,
                    created_by_uid  BIGINT NOT NULL,
                    created_by_name TEXT NOT NULL,
                    created_at      TEXT NOT NULL
                )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_fund_transactions_chat ON fund_transactions(chat_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_fund_transactions_rollcall ON fund_transactions(rollcall_id)")
            conn.commit()
        except Exception:
            conn.rollback()
        try:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS penalty_tiers (
                    id                      SERIAL PRIMARY KEY,
                    chat_id                 BIGINT NOT NULL,
                    name                    TEXT NOT NULL,
                    amount                  INTEGER NOT NULL,
                    description             TEXT DEFAULT NULL,
                    late_minutes_threshold  INTEGER DEFAULT NULL,
                    is_ditch                INTEGER DEFAULT 0,
                    created_at              TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(chat_id, name)
                )
            """)
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS game_closures (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id         INTEGER NOT NULL,
                    rollcall_id     INTEGER NOT NULL UNIQUE,
                    title           TEXT,
                    ground_cost     INTEGER NOT NULL,
                    in_count        INTEGER NOT NULL,
                    subsidy         INTEGER NOT NULL DEFAULT 0,
                    per_head        INTEGER NOT NULL,
                    rounding_step   INTEGER NOT NULL,
                    remainder       INTEGER NOT NULL DEFAULT 0,
                    collector_uid   INTEGER DEFAULT NULL,
                    collector_name  TEXT DEFAULT NULL,
                    collector_paid_ground INTEGER DEFAULT 0,
                    collector_upi   TEXT DEFAULT NULL,
                    group_upi       TEXT DEFAULT NULL,
                    closed_by_uid   INTEGER NOT NULL,
                    closed_by_name  TEXT NOT NULL,
                    created_at      TEXT NOT NULL
                )
            """)
            conn.commit()
        except Exception:
            conn.rollback()
        try:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS dues_entries (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id         INTEGER NOT NULL,
                    rollcall_id     INTEGER DEFAULT NULL,
                    user_id         INTEGER DEFAULT NULL,
                    member_name     TEXT NOT NULL,
                    entry_type      TEXT NOT NULL,
                    amount          INTEGER NOT NULL,
                    memo            TEXT DEFAULT NULL,
                    created_by_uid  INTEGER NOT NULL,
                    created_by_name TEXT NOT NULL,
                    created_at      TEXT NOT NULL
                )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_dues_entries_chat ON dues_entries(chat_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_dues_entries_rollcall ON dues_entries(rollcall_id)")
            conn.commit()
        except Exception:
            conn.rollback()
        try:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS fund_transactions (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id         INTEGER NOT NULL,
                    rollcall_id     INTEGER DEFAULT NULL,
                    txn_type        TEXT NOT NULL,
                    amount          INTEGER NOT NULL,
                    description     TEXT DEFAULT NULL,
                    created_by_uid  INTEGER NOT NULL,
                    created_by_name TEXT NOT NULL,
                    created_at      TEXT NOT NULL
                )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_fund_transactions_chat ON fund_transactions(chat_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_fund_transactions_rollcall ON fund_transactions(rollcall_id)")
            conn.commit()
        except Exception:
            conn.rollback()
        try:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS penalty_tiers (
                    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id                 INTEGER NOT NULL,
                    name                    TEXT NOT NULL,
                    amount                  INTEGER NOT NULL,
                    description             TEXT DEFAULT NULL,
                    late_minutes_threshold  INTEGER DEFAULT NULL,
                    is_ditch                INTEGER DEFAULT 0,
                    created_at              TEXT NOT NULL,
                    UNIQUE(chat_id, name)
                )
            """)
            conn.commit()
        except Exception:
            conn.rollback()

    # is_cancelled — marks rollcalls cancelled before they happened (weather, venue, etc.)
    # Cancelled rollcalls are excluded from attendance rate, streak, and session counts.
    if db_type == 'postgresql':
        try:
            cursor.execute(
                "ALTER TABLE rollcalls ADD COLUMN IF NOT EXISTS is_cancelled BOOLEAN DEFAULT FALSE"
            )
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute(
                "ALTER TABLE rollcalls ADD COLUMN is_cancelled INTEGER DEFAULT 0"
            )
            conn.commit()
        except Exception:
            conn.rollback()  # column already exists — safe to ignore

    # web_direct_login_tokens — admin-issued single-use login URLs for Telegram-down scenarios
    try:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS web_direct_login_tokens (
                token           TEXT PRIMARY KEY,
                chat_id         INTEGER NOT NULL,
                tg_user_id      INTEGER NOT NULL,
                tg_name         TEXT NOT NULL,
                created_by_uid  INTEGER NOT NULL,
                created_by_name TEXT NOT NULL,
                expires_at      TEXT NOT NULL,
                used_at         TEXT DEFAULT NULL,
                created_at      TEXT DEFAULT (datetime('now'))
            )
        """ if db_type != 'postgresql' else """
            CREATE TABLE IF NOT EXISTS web_direct_login_tokens (
                token           TEXT PRIMARY KEY,
                chat_id         BIGINT NOT NULL,
                tg_user_id      BIGINT NOT NULL,
                tg_name         TEXT NOT NULL,
                created_by_uid  BIGINT NOT NULL,
                created_by_name TEXT NOT NULL,
                expires_at      TIMESTAMPTZ NOT NULL,
                used_at         TIMESTAMPTZ DEFAULT NULL,
                created_at      TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        conn.commit()
    except Exception:
        conn.rollback()

    # Add collector_upi to game_closures (per-game collector UPI, distinct from treasury_upi)
    if db_type == 'postgresql':
        try:
            cursor.execute("ALTER TABLE game_closures ADD COLUMN IF NOT EXISTS collector_upi TEXT DEFAULT NULL")
            conn.commit()
        except Exception:
            conn.rollback()
    else:
        try:
            cursor.execute("ALTER TABLE game_closures ADD COLUMN collector_upi TEXT DEFAULT NULL")
            conn.commit()
        except Exception:
            conn.rollback()  # column already exists — safe to ignore

    # Add group_upi to game_closures: the group's address this game was settled
    # with, written when the group moves to another one (freeze_group_upi).
    try:
        cursor.execute("ALTER TABLE game_closures ADD COLUMN "
                       + ("IF NOT EXISTS " if db_type == 'postgresql' else "") + "group_upi TEXT DEFAULT NULL")
        conn.commit()
    except Exception:
        conn.rollback()  # column already exists — safe to ignore

    # ── Performance indexes on monotonically-growing tables ───────────────────
    # These tables only ever grow — nothing prunes them, by design — so a query
    # that scans them gets linearly slower for the life of the deployment. The
    # cost is invisible on a young database and only shows up months in, which
    # is exactly when nobody is looking. Both are IF NOT EXISTS and run on every
    # boot, so existing databases pick them up without a migration.
    #
    #   ghost_events(rollcall_id) — get_rollcall_history() counts ghosts with a
    #       correlated subquery per returned row. Its siblings (users,
    #       proxy_users) are covered by idx_users_rollcall / idx_proxy_users_
    #       rollcall; ghost_events was not, so every /history page scanned the
    #       whole table once per row on the page.
    #   admin_actions(chat_id, created_at) — the audit log pages with
    #       "WHERE chat_id = ? ORDER BY created_at DESC LIMIT ? OFFSET ?", so
    #       the composite serves both the filter and the sort.
    for _idx_sql in (
        "CREATE INDEX IF NOT EXISTS idx_ghost_events_rollcall ON ghost_events(rollcall_id)",
        "CREATE INDEX IF NOT EXISTS idx_late_drops_chat ON late_drops(chat_id)",
        # "Which groups has this person played in" (the portal, their upcoming
        # games, membership checks) — by person, across every group: both
        # tables were read end to end each time.
        "CREATE INDEX IF NOT EXISTS idx_users_user ON users(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_chat_members_user ON chat_members(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_admin_actions_chat_created ON admin_actions(chat_id, created_at)",
    ):
        try:
            cursor.execute(_idx_sql)
            conn.commit()
        except Exception:
            # A missing table (partial schema on an old database) must not
            # abort the rest of create_tables — the index is an optimisation,
            # never a correctness requirement.
            conn.rollback()


def get_or_create_chat(chat_id: int) -> Dict:
    """Get or create chat settings"""
    import uuid as _uuid
    conn = get_connection()
    cursor = None
    try:
        cursor = conn.cursor()
        if db_type == 'postgresql':
            cursor.execute(
                "SELECT * FROM chats WHERE chat_id = %s",
                (chat_id,)
            )
        else:
            cursor.execute(
                "SELECT * FROM chats WHERE chat_id = ?",
                (chat_id,)
            )
        row = cursor.fetchone()
        if row:
            result = dict(row)
        else:
            # Create new chat
            if db_type == 'postgresql':
                cursor.execute(
                    """INSERT INTO chats (chat_id, shh_mode, admin_rights, timezone, absent_limit, ghost_tracking_enabled)
                    VALUES (%s, %s, %s, %s, %s, %s) RETURNING *""",
                    (chat_id, False, False, 'Asia/Kolkata', 1, True)
                )
                result = dict(cursor.fetchone())
            else:
                cursor.execute(
                    """INSERT INTO chats (chat_id, shh_mode, admin_rights, timezone, absent_limit, ghost_tracking_enabled)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (chat_id, 0, 0, 'Asia/Kolkata', 1, 1)
                )
                cursor.execute(
                    "SELECT * FROM chats WHERE chat_id = ?",
                    (chat_id,)
                )
                result = dict(cursor.fetchone())
            conn.commit()
            logging.info(f"Created new chat: {chat_id}")

        import money as _money
        if _money.EXACT and 'paise' in result and result['paise'] is None:
            _start_paise(cursor, chat_id)
            conn.commit()
            cursor.execute(f"SELECT * FROM chats WHERE chat_id = {'%s' if db_type == 'postgresql' else '?'}",
                           (chat_id,))
            result = dict(cursor.fetchone())

        # Lazily generate group_web_token for existing chats that predate this column.
        if not result.get('group_web_token'):
            token = _uuid.uuid4().hex
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"UPDATE chats SET group_web_token = {ph} WHERE chat_id = {ph}",
                (token, chat_id)
            )
            conn.commit()
            result['group_web_token'] = token

        return result
    except Exception as e:
        conn.rollback()
        logging.exception(f"Error in get_or_create_chat: {e}")
        raise
    finally:
        if cursor is not None:
            cursor.close()
        if db_type == 'postgresql':
            release_connection(conn)


def update_chat_group_name(chat_id: int, name: str) -> None:
    """Persist the Telegram group title so it can be displayed in the admin UI."""
    if not name:
        return
    conn = get_connection()
    cursor = None
    try:
        cursor = conn.cursor()
        ph = '%s' if db_type == 'postgresql' else '?'
        cursor.execute(
            f"UPDATE chats SET group_name = {ph} WHERE chat_id = {ph} AND (group_name IS NULL OR group_name != {ph})",
            (name, chat_id, name),
        )
        # Same name: nothing to commit. Postgres counts every commit as a
        # write (write_seq), which would drop every group's cached state.
        if cursor.rowcount:
            conn.commit()
        else:
            conn.rollback()
    except Exception:
        logging.exception(f"update_chat_group_name({chat_id})")
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        if cursor is not None:
            cursor.close()
        if db_type == 'postgresql':
            release_connection(conn)


def get_chat_by_group_web_token(token: str) -> Optional[Dict]:
    """Look up a chat by its permanent group web token."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(f"SELECT * FROM chats WHERE group_web_token = {ph}", (token,))
            row = cursor.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logging.exception(f"Error in get_chat_by_group_web_token: {e}")
        return None


_VALID_CHAT_FIELDS = {
    'shh_mode', 'admin_rights', 'timezone', 'absent_limit',
    'ghost_tracking_enabled', 'group_name', 'group_web_token',
    'upi_vpa', 'treasury_upi', 'dues_round_step', 'currency', 'late_tags_off',
    'penalty_late_t1', 'penalty_late_t2', 'penalty_late_t3', 'penalty_ditch',
    'dues_enabled', 'dues_self_paid_mode',
    'auto_buzz_hours', 'dues_weekly_nudge', 'dues_report_enabled', 'last_idle_nudge',
    'collector_rotation', 'last_collector_uid', 'dues_epoch',
    'reminder_before_close_hours', 'reminder_after_open_hours',
    'admin_source', 'vote_digest_hours', 'weather_alerts', 'teams_enabled',
    'join_approval', 'buzz_mute_after', 'sport',
}

# Columns declared BOOLEAN in the Postgres schema. SQLite has no bool type and
# stores 0/1, so callers pass ints interchangeably with bools -- Postgres
# rejects an int for a boolean column ("column is of type boolean but
# expression is of type integer") and, because update_chat_settings swallows
# its exception, the write silently no-ops. Coerce on the way in.
_BOOLEAN_CHAT_FIELDS = {
    'shh_mode', 'admin_rights', 'ghost_tracking_enabled', 'dues_enabled',
}

def update_chat_settings(chat_id: int, **kwargs) -> bool:
    """Update chat settings"""
    for key in kwargs:
        if key not in _VALID_CHAT_FIELDS:
            raise ValueError(f"update_chat_settings: invalid field '{key}'")
    try:
        with _cursor(commit=True) as cursor:

            # Build UPDATE query dynamically
            fields = []
            values = []

            for key, value in kwargs.items():
                fields.append(f"{key} = %s" if db_type == 'postgresql' else f"{key} = ?")
                # Convert boolean to int for SQLite
                if db_type == 'sqlite' and isinstance(value, bool):
                    value = 1 if value else 0
                # ...and int to boolean for Postgres' strict BOOLEAN columns
                elif (db_type == 'postgresql' and key in _BOOLEAN_CHAT_FIELDS
                        and isinstance(value, int) and not isinstance(value, bool)):
                    value = bool(value)
                values.append(value)
        
            if not fields:
                return True
        
            values.append(chat_id)
            query = f"UPDATE chats SET {', '.join(fields)} WHERE chat_id = {'%s' if db_type == 'postgresql' else '?'}"
        
            cursor.execute(query, values)
            logging.info(f"Updated chat settings for {chat_id}: {kwargs}")
            return True
    except Exception as e:
        # Raise rather than return False: every caller discarded the result,
        # so a failed write used to be indistinguishable from success and the
        # handler went on to announce "done". The driver error stays in the
        # log; the exception message is generic so nothing leaks into chat.
        logging.exception(f"Error updating chat settings: {e}")
        raise databaseError("⚠️ Couldn't save that setting — please try again.") from e

def create_rollcall(chat_id: int, title: str, timezone: str = 'Asia/Kolkata', web_token: Optional[str] = None) -> int:
    """Create a new rollcall and return its ID"""
    try:
        with _cursor(commit=True) as cursor:

            # Ensure chat exists
            get_or_create_chat(chat_id)

            if db_type == 'postgresql':
                cursor.execute(
                    """INSERT INTO rollcalls (chat_id, title, timezone, web_token)
                       VALUES (%s, %s, %s, %s) RETURNING id""",
                    (chat_id, title, timezone, web_token)
                )
                rollcall_id = cursor.fetchone()[0]
            else:
                cursor.execute(
                    """INSERT INTO rollcalls (chat_id, title, timezone, web_token)
                       VALUES (?, ?, ?, ?)""",
                    (chat_id, title, timezone, web_token)
                )
                rollcall_id = cursor.lastrowid
        
            logging.info(f"Created rollcall {rollcall_id} for chat {chat_id}: {title}")
            _webhook("rollcall.opened", chat_id=chat_id, rollcall_id=rollcall_id, data={"title": title})
            return rollcall_id
    except Exception as e:
        logging.exception(f"Error creating rollcall: {e}")
        raise

def ensure_rollcall_stats(rollcall_id: int) -> None:
    """
    Ensure a rollcall_stats row exists for this rollcall.
    Called once at rollcall creation so increment_rollcall_stat never fails silently.
    """
    try:
        with _cursor(commit=True) as cursor:
            if db_type == 'postgresql':
                cursor.execute(
                    """
                    INSERT INTO rollcall_stats (rollcall_id, total_in, total_out, total_maybe)
                    VALUES (%s, 0, 0, 0)
                    ON CONFLICT (rollcall_id) DO NOTHING
                    """,
                    (rollcall_id,),
                )
            else:
                cursor.execute(
                    """
                    INSERT OR IGNORE INTO rollcall_stats (rollcall_id, total_in, total_out, total_maybe)
                    VALUES (?, 0, 0, 0)
                    """,
                    (rollcall_id,),
                )
            logging.info(f"Ensured rollcall_stats row for rollcall {rollcall_id}")
    except Exception as e:
        logging.exception(f"Error ensuring rollcall_stats: {e}")


def get_rollcall(rollcall_id: int) -> Optional[Dict]:
    """Get rollcall by ID"""
    try:
        with _cursor() as cursor:
        
            if db_type == 'postgresql':
                cursor.execute(
                    "SELECT * FROM rollcalls WHERE id = %s",
                    (rollcall_id,)
                )
            else:
                cursor.execute(
                    "SELECT * FROM rollcalls WHERE id = ?",
                    (rollcall_id,)
                )
        
            row = cursor.fetchone()
        
            if row:
                return dict(row)
            return None
    except Exception as e:
        logging.exception(f"Error getting rollcall: {e}")
        return None


_titles_cache: Dict[int, tuple] = {}        # chat_id → (write_seq, {title: rows})


def get_games_titled(chat_id: int, title: Optional[str]) -> List[Dict]:
    """The group's ended games of one title (None or "<Empty>": untitled),
    oldest first, with what review.game_day reads. Cached until the next
    commit: a list of dues asks once per game and person."""
    seq, held = write_seq(), _titles_cache.get(chat_id)
    if held is None or held[0] != seq:
        ph = "%s" if db_type == "postgresql" else "?"
        off = "FALSE" if db_type == "postgresql" else "0"
        names: Dict[str, list] = {}
        with _cursor() as cursor:
            cursor.execute(f"SELECT id, title, finalize_date, timezone, created_at, ended_at FROM rollcalls WHERE chat_id = {ph}"
                           f" AND ended_at IS NOT NULL AND COALESCE(is_cancelled, {off}) = {off} ORDER BY id", (chat_id,))
            for r in cursor.fetchall():
                r = dict(r)
                names.setdefault(_title_key(r["title"]), []).append(r)
        held = (seq, names)
        _titles_cache[chat_id] = held
        while len(_titles_cache) > 64:
            _titles_cache.pop(next(iter(_titles_cache)))
    return held[1].get(_title_key(title), [])


def _title_key(title: Optional[str]) -> str:
    return "" if not title or title == "<Empty>" else title.strip().casefold()


def get_rollcall_in_chat(rollcall_id, chat_id: int) -> Optional[Dict]:
    """get_rollcall, but only if the rollcall belongs to `chat_id`.

    For any rollcall id that arrives from outside — above all a button's
    callback_data, which Telegram relays without checking it against the
    buttons the bot actually posted, so a modified client can send any id
    from a chat of its own. Rollcall ids are sequential; without this an
    admin of one group could read or review another group's sessions.
    """
    try:
        row = get_rollcall(int(rollcall_id))
    except (TypeError, ValueError):
        return None
    if row is None or row.get("chat_id") is None:
        return None
    return row if int(row["chat_id"]) == int(chat_id) else None


def get_rollcall_by_web_token(token: str) -> Optional[Dict]:
    """Get an active rollcall by its magic-link web_token."""
    try:
        with _cursor() as cursor:
            if db_type == 'postgresql':
                cursor.execute(
                    "SELECT * FROM rollcalls WHERE web_token = %s AND is_active = TRUE",
                    (token,)
                )
            else:
                cursor.execute(
                    "SELECT * FROM rollcalls WHERE web_token = ? AND is_active = 1",
                    (token,)
                )
            row = cursor.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logging.exception(f"Error looking up rollcall by web_token: {e}")
        return None


def is_closed_rollcall_panel(chat_id: int, panel_msg_id: int) -> bool:
    """True if `panel_msg_id` is the recorded panel of a rollcall in this chat
    that has ended or been cancelled. Lets a pre-id panel button tell "my
    rollcall closed" apart from "my rollcall is still #N"."""
    ph = '%s' if db_type == 'postgresql' else '?'
    inactive = 'FALSE' if db_type == 'postgresql' else '0'
    with _cursor() as cursor:
        cursor.execute(
            f"SELECT 1 FROM rollcalls WHERE chat_id = {ph} AND panel_msg_id = {ph} "
            f"AND is_active = {inactive} LIMIT 1",
            (chat_id, panel_msg_id),
        )
        return cursor.fetchone() is not None


_VALID_ROLLCALL_FIELDS = {
    'chat_id', 'title', 'is_active', 'finalize_date', 'location',
    'event_fee', 'in_list_limit', 'panel_msg_id', 'web_token',
    'timezone', 'reminder_hours', 'template_name', 'created_at',
    'is_cancelled',
    'collector_uid', 'collector_name', 'collector_paid_ground', 'collector_upi',
    'auto_buzz_sent',
    'reminder_before_close_sent', 'reminder_after_open_sent',
    'teams_count', 'teams_locked', 'teams_published_at', 'lineup',
}

# The rollcalls columns that are BOOLEAN on Postgres — same int-vs-bool trap as
# _BOOLEAN_CHAT_FIELDS. Note the three *_sent flags and auto_buzz_sent are
# genuinely INTEGER here and must NOT be coerced.
_BOOLEAN_ROLLCALL_FIELDS = {
    'is_active', 'is_cancelled', 'absent_marked',
}

def update_rollcall(rollcall_id: int, **kwargs) -> bool:
    """Update rollcall fields"""
    for key in kwargs:
        if key not in _VALID_ROLLCALL_FIELDS:
            raise ValueError(f"update_rollcall: invalid field '{key}'")
    try:
        with _cursor(commit=True) as cursor:

            # Build UPDATE query dynamically
            fields = []
            values = []

            for key, value in kwargs.items():
                fields.append(f"{key} = %s" if db_type == 'postgresql' else f"{key} = ?")
                # int -> bool for Postgres' strict BOOLEAN columns; callers pass
                # 0/1 interchangeably because SQLite has no bool type.
                if (db_type == 'postgresql' and key in _BOOLEAN_ROLLCALL_FIELDS
                        and isinstance(value, int) and not isinstance(value, bool)):
                    value = bool(value)
                values.append(value)

            if not fields:
                return True

            values.append(rollcall_id)
            query = f"UPDATE rollcalls SET {', '.join(fields)} WHERE id = {'%s' if db_type == 'postgresql' else '?'}"
        
            cursor.execute(query, values)
            logging.info(f"Updated rollcall {rollcall_id}: {kwargs}")
            return True
    except Exception as e:
        logging.exception(f"Error updating rollcall: {e}")
        raise databaseError("⚠️ Couldn't save that change — please try again.") from e

def get_active_rollcalls(chat_id: int) -> List[Dict]:
    """Get all active rollcalls for a chat"""
    try:
        with _cursor() as cursor:
        
            if db_type == 'postgresql':
                cursor.execute(
                    """SELECT * FROM rollcalls 
                       WHERE chat_id = %s AND is_active = TRUE
                       ORDER BY created_at ASC, id ASC""",
                    (chat_id,)
                )
            else:
                cursor.execute(
                    """SELECT * FROM rollcalls 
                       WHERE chat_id = ? AND is_active = 1
                       ORDER BY created_at ASC, id ASC""",
                    (chat_id,)
                )
        
            rows = cursor.fetchall()
            result = []
            for row in rows:
                result.append(dict(row))
        
            return result
    except Exception as e:
        # Raise, never []: the manager keeps what this returns for as long as
        # the bot runs, so one failed read said "no rollcall is open" until
        # the next restart.
        logging.exception(f"Error getting active rollcalls: {e}")
        raise

def create_or_update_template(
    chatid: int,
    name: str,
    title: Optional[str] = None,
    inlistlimit: Optional[int] = None,
    location: Optional[str] = None,
    eventfee: Optional[str] = None,
    offsetdays: Optional[int] = None,
    offsethours: Optional[int] = None,
    offsetminutes: Optional[int] = None,
    event_day: Optional[str] = None,
    event_time: Optional[str] = None,
) -> bool:
    """
    Create or update a template for a chat.
    Uniqueness is (chatid, name).
    """
    try:
        with _cursor(commit=True) as cursor:
            if db_type == "postgresql":
                cursor.execute(
                    """
                    INSERT INTO templates
                        (chatid, name, title, inlistlimit, location, eventfee,
                         offsetdays, offsethours, offsetminutes,event_day, event_time)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (chatid, name) DO UPDATE SET
                        title = EXCLUDED.title,
                        inlistlimit = EXCLUDED.inlistlimit,
                        location = EXCLUDED.location,
                        eventfee = EXCLUDED.eventfee,
                        offsetdays = EXCLUDED.offsetdays,
                        offsethours = EXCLUDED.offsethours,
                        offsetminutes = EXCLUDED.offsetminutes,
                        event_day = EXCLUDED.event_day,
                        event_time = EXCLUDED.event_time
                    """,
                    (
                        chatid,
                        name,
                        title,
                        inlistlimit,
                        location,
                        eventfee,
                        offsetdays,
                        offsethours,
                        offsetminutes,
                        event_day, 
                        event_time
                    ),
                )
            else:
                # SQLite: preserve existing schedule columns (INSERT OR REPLACE would reset them to NULL)
                cursor.execute(
                    "SELECT id, schedule_day, schedule_time, schedule_enabled, last_scheduled_date, recurrence_type "
                    "FROM templates WHERE chatid = ? AND name = ?",
                    (chatid, name)
                )
                existing_row = cursor.fetchone()
                if existing_row:
                    existing_row = dict(existing_row)
                    row_id        = existing_row['id']
                    sched_day     = existing_row['schedule_day']
                    sched_time    = existing_row['schedule_time']
                    sched_enabled = existing_row['schedule_enabled']
                    sched_last    = existing_row['last_scheduled_date']
                    sched_recur   = existing_row['recurrence_type'] or 'weekly'
                else:
                    row_id = sched_day = sched_time = sched_last = None
                    sched_enabled = 0
                    sched_recur = 'weekly'
                cursor.execute(
                    """
                    INSERT OR REPLACE INTO templates
                    (
                        id, chatid, name, title, inlistlimit, location, eventfee,
                        offsetdays, offsethours, offsetminutes, event_day, event_time,
                        schedule_day, schedule_time, schedule_enabled, last_scheduled_date, recurrence_type
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row_id,
                        chatid, name, title, inlistlimit, location, eventfee,
                        offsetdays, offsethours, offsetminutes, event_day, event_time,
                        sched_day, sched_time, sched_enabled, sched_last, sched_recur
                    ),
                )
        
            return True
    except Exception as e:
        logging.exception(f"Error creating/updating template: {e}")
        return False


def clear_rollcall_reminder(rollcall_id: int) -> bool:
    """Persist `reminder_hours = NULL` for a rollcall — call this RIGHT AFTER
    the pre-close reminder is sent so a bot restart doesn't re-fire it.

    Before this helper existed, the reminder fire path set
    `rollcall.reminder = None` in memory only. On bot restart, models.RollCall
    reloads reminder_hours from the DB row (still set), and the freshly-
    started check loop sees `now >= reminder_time` and sends the reminder
    AGAIN. This persists the clear so restart can't double-fire.
    """
    conn = get_connection()
    cursor = None
    try:
        cursor = conn.cursor()
        ph = '%s' if db_type == 'postgresql' else '?'
        cursor.execute(
            f"UPDATE rollcalls SET reminder_hours = NULL WHERE id = {ph}",
            (rollcall_id,),
        )
        conn.commit()
        return True
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        logging.exception(f"Error clearing rollcall reminder: {e}")
        return False
    finally:
        if cursor is not None:
            cursor.close()
        if db_type == 'postgresql':
            release_connection(conn)


def end_rollcall(rollcall_id: int) -> bool:
    """Mark a rollcall as ended"""
    try:
        with _cursor(commit=True) as cursor:
        
            if db_type == 'postgresql':
                cursor.execute(
                    """UPDATE rollcalls SET
                       is_active = FALSE,
                       ended_at = CURRENT_TIMESTAMP
                       WHERE id = %s""",
                    (rollcall_id,)
                )
            else:
                cursor.execute(
                    """UPDATE rollcalls SET
                       is_active = 0,
                       ended_at = CURRENT_TIMESTAMP
                       WHERE id = ?""",
                    (rollcall_id,)
                )
        
            # Published team versions are only for undoing changes while the
            # game is open (services/teams.py) — nothing to restore after.
            cursor.execute(f"DELETE FROM rollcall_team_versions WHERE rollcall_id = {ph()}",
                           (rollcall_id,))
            logging.info(f"Ended rollcall {rollcall_id}")
        _webhook_rollcall_closed(rollcall_id)
        return True
    except Exception as e:
        # Must raise: rollcall_manager.end_rollcall pops the rollcall from the
        # in-memory cache straight after this call, so swallowing left the
        # rollcall still active in the DB but gone from memory — and it came
        # back as active on the next restart.
        logging.exception(f"Error ending rollcall: {e}")
        raise databaseError("⚠️ Couldn't end the rollcall — please try again.") from e


def get_all_chat_ids() -> List[int]:
    """Return all known chat IDs from the chats table."""
    conn = get_connection()
    cursor = None
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT chat_id FROM chats")
        return [row['chat_id'] for row in cursor.fetchall()]
    except Exception as e:
        logging.exception(f"Error fetching all chat IDs: {e}")
        return []
    finally:
        if cursor is not None:
            cursor.close()
        if db_type == 'postgresql' and conn:
            release_connection(conn)


_VALID_STATUSES = {'in', 'out', 'maybe', 'waitlist'}


def reorder_waitlist(rollcall_id: int, ordered_ids: list) -> None:
    """Rewrite wait_pos 1..N for the rollcall's waitlist in `ordered_ids`
    order (int → real member, str → proxy name).

    Waitlist positions are otherwise only ever appended at the end, which is
    right for someone joining the queue and wrong for someone pushed OFF the
    IN list by a lowered limit — they were already ahead of every waiter.
    """
    ph = '%s' if db_type == 'postgresql' else '?'
    with _cursor(commit=True) as cursor:
        for pos, uid in enumerate(ordered_ids, start=1):
            if isinstance(uid, int):
                cursor.execute(
                    f"UPDATE users SET wait_pos = {ph} WHERE rollcall_id = {ph} "
                    f"AND user_id = {ph} AND status = 'waitlist'",
                    (pos, rollcall_id, uid),
                )
            else:
                cursor.execute(
                    f"UPDATE proxy_users SET wait_pos = {ph} WHERE rollcall_id = {ph} "
                    f"AND name = {ph} AND status = 'waitlist'",
                    (pos, rollcall_id, str(uid)),
                )


# Where each list keeps its order. MAYBE shares out_pos: nobody is on both, and
# positions are only ever compared within one list. Without one the MAYBE list
# came back in first-vote order after every restart.
_POS_COL = {'in': 'in_pos', 'out': 'out_pos', 'maybe': 'out_pos', 'waitlist': 'wait_pos'}


def _list_positions(cursor, rollcall_id: int, status: str, existing) -> tuple:
    """(in_pos, out_pos, wait_pos) to save with a vote. Someone who stays in
    a list keeps their place (only their note changed); anyone arriving —
    also back again, e.g. returning to the waitlist — goes to its end."""
    col = _POS_COL[status]
    row = dict(existing) if existing else {}
    pos = row.get(col) if row.get('status') == status else None
    if pos is None:
        pos = _next_pos_with_cursor(cursor, rollcall_id, status)
    return tuple(pos if c == col else None for c in ('in_pos', 'out_pos', 'wait_pos'))


def _next_pos_with_cursor(cursor, rollcall_id: int, status: str) -> int:
    """Return next position using the caller's cursor — avoids a second connection and eliminates
    the TOCTOU race between the MAX query and the subsequent INSERT on PostgreSQL."""
    col = _POS_COL[status]
    ph = '%s' if db_type == 'postgresql' else '?'
    cursor.execute(
        f"SELECT COALESCE(MAX({col}), 0) FROM users WHERE rollcall_id = {ph} AND status = {ph}",
        (rollcall_id, status)
    )
    max_real = int(cursor.fetchone()[0] or 0)
    cursor.execute(
        f"SELECT COALESCE(MAX({col}), 0) FROM proxy_users WHERE rollcall_id = {ph} AND status = {ph}",
        (rollcall_id, status)
    )
    max_proxy = int(cursor.fetchone()[0] or 0)
    return max(max_real, max_proxy) + 1


def _log_vote(cursor, rollcall_id: int, user_id, name: str, old: Optional[str], new: str) -> None:
    """One row in the activity log (admin_actions, action_type 'vote') per
    real change of someone's vote — in the vote's own transaction, so the
    log never disagrees with the lists. admin_id is the voter (0 for a
    guest). Hidden from the admin audit log; pruned after 90 days
    (prune_vote_log). Read by services/activity.py."""
    if old == new:
        return
    ph = '%s' if db_type == 'postgresql' else '?'
    cursor.execute(
        f"INSERT INTO admin_actions (chat_id, admin_id, admin_name, action_type, target_name, rollcall_id, details) "
        f"SELECT chat_id, {ph}, {ph}, 'vote', {ph}, id, {ph} FROM rollcalls WHERE id = {ph}",
        (user_id if isinstance(user_id, int) else 0, name or "", new, old or "", rollcall_id))


def prune_vote_log(days: int = 90) -> int:
    """Delete vote and team-change rows of the activity log older than `days`
    (members' everyday actions — the admin audit log never shows them)."""
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    cutoff = (_dt.now(_tz.utc) - _td(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    ph = '%s' if db_type == 'postgresql' else '?'
    with _cursor(commit=True) as cursor:
        cursor.execute(f"DELETE FROM admin_actions WHERE action_type IN ('vote', 'teams') AND created_at < {ph}",
                       (cutoff,))
        return cursor.rowcount or 0


def add_or_update_user(rollcall_id: int, user_id: int, first_name: str, username: str, status: str, comment: str = '') -> bool:
    """Insert or update a regular user. Position assigned once per bucket, preserved on re-entry."""
    if status not in _VALID_STATUSES:
        logging.error(f"add_or_update_user: invalid status '{status}' for user {user_id}")
        return False
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'

            # Fetch existing positions and current status
            cursor.execute(
                f"SELECT in_pos, out_pos, wait_pos, status FROM users WHERE rollcall_id = {ph} AND user_id = {ph}",
                (rollcall_id, user_id)
            )
            existing = cursor.fetchone()
            _prev_vote = dict(existing)['status'] if existing else None

            in_pos, out_pos, wait_pos = _list_positions(cursor, rollcall_id, status, existing)

            if db_type == 'postgresql':
                cursor.execute("""
                    INSERT INTO users (rollcall_id, user_id, first_name, username, status, comment, in_pos, out_pos, wait_pos)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (rollcall_id, user_id) DO UPDATE SET
                        first_name = EXCLUDED.first_name,
                        username   = EXCLUDED.username,
                        status     = EXCLUDED.status,
                        comment    = EXCLUDED.comment,
                        in_pos     = EXCLUDED.in_pos,
                        out_pos    = EXCLUDED.out_pos,
                        wait_pos   = EXCLUDED.wait_pos,
                        updated_at = CURRENT_TIMESTAMP
                """, (rollcall_id, user_id, first_name, username, status, comment, in_pos, out_pos, wait_pos))
            else:
                cursor.execute("""
                    INSERT INTO users (rollcall_id, user_id, first_name, username, status, comment, in_pos, out_pos, wait_pos)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(rollcall_id, user_id) DO UPDATE SET
                        first_name = excluded.first_name,
                        username   = excluded.username,
                        status     = excluded.status,
                        comment    = excluded.comment,
                        in_pos     = excluded.in_pos,
                        out_pos    = excluded.out_pos,
                        wait_pos   = excluded.wait_pos,
                        updated_at = CURRENT_TIMESTAMP
                """, (rollcall_id, user_id, first_name, username, status, comment, in_pos, out_pos, wait_pos))

            # Any vote answers every buzz they had in this chat (buzz_mute).
            cursor.execute(
                f"UPDATE buzz_log SET responded = 1 WHERE user_id = {ph} AND responded = 0 AND "
                f"chat_id = (SELECT chat_id FROM rollcalls WHERE id = {ph})", (user_id, rollcall_id))
            _log_vote(cursor, rollcall_id, user_id, first_name, _prev_vote, status)
            _webhook("vote.changed", rollcall_id=rollcall_id,
                     data={"member": {"user_id": user_id, "name": first_name, "username": username,
                                      "guest": False}, "status": status, "comment": comment or ""})
            return True
    except Exception as e:
        logging.exception(f"Error add/update user: {e}")
        raise


def add_or_update_proxy_user(rollcall_id: int, name: str, status: str, comment: str = '', proxy_owner_id: Optional[int] = None) -> bool:
    """Add or update a proxy user with position tracking."""
    if status not in _VALID_STATUSES:
        logging.error(f"add_or_update_proxy_user: invalid status '{status}' for proxy '{name}'")
        return False
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'

            # Fetch existing positions and current status
            cursor.execute(
                f"SELECT in_pos, out_pos, wait_pos, status FROM proxy_users WHERE rollcall_id = {ph} AND name = {ph}",
                (rollcall_id, name)
            )
            existing = cursor.fetchone()
            _prev_vote = dict(existing)['status'] if existing else None

            in_pos, out_pos, wait_pos = _list_positions(cursor, rollcall_id, status, existing)

            if db_type == 'postgresql':
                cursor.execute("""
                    INSERT INTO proxy_users (rollcall_id, name, status, comment, proxy_owner_id, in_pos, out_pos, wait_pos, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                    ON CONFLICT (rollcall_id, name) DO UPDATE SET
                        status         = EXCLUDED.status,
                        comment        = EXCLUDED.comment,
                        proxy_owner_id = EXCLUDED.proxy_owner_id,
                        in_pos         = EXCLUDED.in_pos,
                        out_pos        = EXCLUDED.out_pos,
                        wait_pos       = EXCLUDED.wait_pos,
                        updated_at     = CURRENT_TIMESTAMP
                """, (rollcall_id, name, status, comment, proxy_owner_id, in_pos, out_pos, wait_pos))
            else:
                cursor.execute("""
                    INSERT INTO proxy_users (rollcall_id, name, status, comment, proxy_owner_id, in_pos, out_pos, wait_pos, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(rollcall_id, name) DO UPDATE SET
                        status         = excluded.status,
                        comment        = excluded.comment,
                        proxy_owner_id = excluded.proxy_owner_id,
                        in_pos         = excluded.in_pos,
                        out_pos        = excluded.out_pos,
                        wait_pos       = excluded.wait_pos,
                        updated_at     = excluded.updated_at
                """, (rollcall_id, name, status, comment, proxy_owner_id, in_pos, out_pos, wait_pos))

            _log_vote(cursor, rollcall_id, None, name, _prev_vote, status)
            _webhook("vote.changed", rollcall_id=rollcall_id,
                     data={"member": {"user_id": None, "name": name, "guest": True}, "status": status,
                           "comment": comment or ""})
            return True
    except Exception as e:
        # A dropped proxy write means the vote exists in memory but not on
        # disk — it silently disappears at the next restart.
        logging.exception(f"Error adding/updating proxy user: {e}")
        raise databaseError("⚠️ Couldn't save that vote — please try again.") from e

def get_all_users(rollcall_id: int):
    """
    Get all users (real + proxy) for a rollcall.
    Ordering:
    - Grouped by status (in, out, maybe, waitlist).
    - Within a list, by position (_POS_COL), then created_at.
    """
    try:
        with _cursor() as cursor:
            if db_type == "postgresql":
                cursor.execute(
                    """
                    SELECT id, rollcall_id, user_id, first_name, username,
                           status, comment, in_pos, out_pos, wait_pos,
                           created_at, updated_at
                    FROM users WHERE rollcall_id = %s
                    ORDER BY
                        CASE status
                            WHEN 'in'       THEN 1
                            WHEN 'out'      THEN 2
                            WHEN 'maybe'    THEN 3
                            WHEN 'waitlist' THEN 4
                            ELSE 5
                        END,
                        CASE status
                            WHEN 'in'       THEN COALESCE(in_pos, 0)
                            WHEN 'out'      THEN COALESCE(out_pos, 0)
                            WHEN 'maybe'    THEN COALESCE(out_pos, 0)
                            WHEN 'waitlist' THEN COALESCE(wait_pos, 0)
                            ELSE 0
                        END,
                        created_at ASC
                    """,
                    (rollcall_id,),
                )
            else:
                cursor.execute(
                    """
                    SELECT id, rollcall_id, user_id, first_name, username,
                           status, comment, in_pos, out_pos, wait_pos,
                           created_at, updated_at
                    FROM users WHERE rollcall_id = ?
                    ORDER BY
                        CASE status
                            WHEN 'in'       THEN 1
                            WHEN 'out'      THEN 2
                            WHEN 'maybe'    THEN 3
                            WHEN 'waitlist' THEN 4
                            ELSE 5
                        END,
                        CASE status
                            WHEN 'in'       THEN COALESCE(in_pos, 0)
                            WHEN 'out'      THEN COALESCE(out_pos, 0)
                            WHEN 'maybe'    THEN COALESCE(out_pos, 0)
                            WHEN 'waitlist' THEN COALESCE(wait_pos, 0)
                            ELSE 0
                        END,
                        created_at ASC
                    """,
                    (rollcall_id,),
                )
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        # Raise, never [] — as in get_proxy_users_by_status.
        logging.exception(f"Error getting all users: {e}")
        raise


def get_proxy_users_by_status(rollcall_id: int, status: str) -> List[Dict]:
    """Get proxy users by status ordered by position"""
    try:
        with _cursor() as cursor:
            if db_type == 'postgresql':
                cursor.execute(
                    """
                    SELECT * FROM proxy_users
                    WHERE rollcall_id = %s AND status = %s
                    ORDER BY
                        CASE status
                            WHEN 'in'       THEN COALESCE(in_pos, 0)
                            WHEN 'out'      THEN COALESCE(out_pos, 0)
                            WHEN 'maybe'    THEN COALESCE(out_pos, 0)
                            WHEN 'waitlist' THEN COALESCE(wait_pos, 0)
                            ELSE 0
                        END ASC,
                        created_at ASC
                    """,
                    (rollcall_id, status)
                )
            else:
                cursor.execute(
                    """
                    SELECT * FROM proxy_users
                    WHERE rollcall_id = ? AND status = ?
                    ORDER BY
                        CASE status
                            WHEN 'in'       THEN COALESCE(in_pos, 0)
                            WHEN 'out'      THEN COALESCE(out_pos, 0)
                            WHEN 'maybe'    THEN COALESCE(out_pos, 0)
                            WHEN 'waitlist' THEN COALESCE(wait_pos, 0)
                            ELSE 0
                        END ASC,
                        created_at ASC
                    """,
                    (rollcall_id, status)
                )
            rows = cursor.fetchall()
            return [dict(row) for row in rows]
    except Exception as e:
        # Raise, never []: the caller is loading a rollcall's lists, and an
        # empty answer would show (and keep) a list without its guests.
        logging.exception(f"Error getting proxy users: {e}")
        raise


def delete_template(chatid: int, name: str) -> bool:
    """
    Delete a template for a chat by name.
    """
    try:
        with _cursor(commit=True) as cursor:
            if db_type == "postgresql":
                cursor.execute(
                    "DELETE FROM templates WHERE chatid = %s AND name = %s",
                    (chatid, name),
                )
            else:
                cursor.execute(
                    "DELETE FROM templates WHERE chatid = ? AND name = ?",
                    (chatid, name),
                )
            return cursor.rowcount > 0
    except Exception as e:
        logging.exception(f"Error deleting template: {e}")
        return False


def set_template_schedule(chatid: int, name: str, schedule_day: Optional[str], schedule_time: str, recurrence_type: str = 'weekly', schedule_expires_at: Optional[str] = None, last_scheduled_date: Optional[str] = None) -> bool:
    """Set schedule day/time and enable auto-start for a template.
    schedule_day is None for daily recurrence (no weekday to match).
    schedule_expires_at ("YYYY-MM-DD") is when this auto-disables itself —
    see check_template_schedules in check_reminders.py.

    last_scheduled_date is left as-is unless a date is passed. It used to be
    reset to NULL on every call — and every web template edit re-saves the
    schedule — so the scheduler forgot today's fire (a second rollcall
    inside the 30-minute window) and biweekly lost its 14-day anchor.
    services.templates.set_schedule decides what it should be."""
    try:
        with _cursor(commit=True) as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            enabled = True if db_type == "postgresql" else 1
            sets = (f"schedule_day = {ph}, schedule_time = {ph}, schedule_enabled = {ph}, "
                    f"recurrence_type = {ph}, schedule_expires_at = {ph}")
            params = [schedule_day, schedule_time, enabled, recurrence_type, schedule_expires_at]
            if last_scheduled_date is not None:
                sets += f", last_scheduled_date = {ph}"
                params.append(last_scheduled_date)
            cursor.execute(
                f"UPDATE templates SET {sets} WHERE chatid = {ph} AND name = {ph}",
                (*params, chatid, name),
            )
            return cursor.rowcount > 0
    except Exception as e:
        logging.exception(f"Error setting template schedule: {e}")
        return False


def disable_template_schedule(chatid: int, name: str) -> bool:
    """Disable auto-start scheduling for a template."""
    try:
        with _cursor(commit=True) as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            disabled = False if db_type == "postgresql" else 0
            cursor.execute(
                f"UPDATE templates SET schedule_enabled = {ph} WHERE chatid = {ph} AND name = {ph}",
                (disabled, chatid, name),
            )
            return cursor.rowcount > 0
    except Exception as e:
        logging.exception(f"Error disabling template schedule: {e}")
        return False


def enable_template_schedule(chatid: int, name: str, last_scheduled_date: Optional[str] = None) -> bool:
    """Re-enable scheduling for a template using its previously saved schedule parameters.

    last_scheduled_date, when given, is stored too (in the same UPDATE, so the
    scheduler can never see the schedule on without it)."""
    try:
        with _cursor(commit=True) as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            enabled = True if db_type == "postgresql" else 1
            if last_scheduled_date:
                cursor.execute(
                    f"UPDATE templates SET schedule_enabled = {ph}, last_scheduled_date = {ph} "
                    f"WHERE chatid = {ph} AND name = {ph}",
                    (enabled, last_scheduled_date, chatid, name),
                )
            else:
                cursor.execute(
                    f"UPDATE templates SET schedule_enabled = {ph} WHERE chatid = {ph} AND name = {ph}",
                    (enabled, chatid, name),
                )
            return cursor.rowcount > 0
    except Exception as e:
        logging.exception(f"Error enabling template schedule: {e}")
        return False


def update_template_last_scheduled_date(chatid: int, name: str, date_str: str) -> bool:
    """Record the date (YYYY-MM-DD) when a template was last auto-started.

    A compare-and-swap claim (only updates if last_scheduled_date isn't
    already date_str) — under normal single-process operation the caller
    only reaches this after confirming the template isn't already stamped
    for today, so this always succeeds; it's what stops two overlapping
    scheduler processes (e.g. a brief rolling-restart overlap) from both
    passing that earlier check and both auto-starting the same occurrence."""
    try:
        with _cursor(commit=True) as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"UPDATE templates SET last_scheduled_date = {ph} WHERE chatid = {ph} AND name = {ph} "
                f"AND (last_scheduled_date IS NULL OR last_scheduled_date != {ph})",
                (date_str, chatid, name, date_str),
            )
            return cursor.rowcount > 0
    except Exception as e:
        logging.exception(f"Error updating last_scheduled_date: {e}")
        return False


def get_all_scheduled_templates() -> List[Dict]:
    """Return all templates with schedule_enabled=True across all chats."""
    try:
        with _cursor() as cursor:
            if db_type == "postgresql":
                cursor.execute("SELECT * FROM templates WHERE schedule_enabled = TRUE")
            else:
                cursor.execute("SELECT * FROM templates WHERE schedule_enabled = 1")
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        logging.exception(f"Error fetching scheduled templates: {e}")
        return []


def delete_user_by_name(rollcall_id: int, name: str) -> bool:
    """Delete a user by name — checks proxy_users first, then real users.
    Matches @username uniquely; first_name is only used when it identifies
    exactly one user (otherwise we refuse to delete to avoid wiping the
    wrong account when two real users share a first name)."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'

            # Try proxy_users FIRST (named proxy should be removed before real user)
            cursor.execute(
                f"DELETE FROM proxy_users WHERE rollcall_id = {ph} AND name = {ph}",
                (rollcall_id, name)
            )
            rows_deleted = cursor.rowcount
            # Who the activity log names: the guest by name, or — when the
            # name matched a real member below — that member's id and name,
            # so the feed never calls a member "(guest)".
            removed_uid, removed_name = 0, name

            # Their no-show record stays: taking a guest off today's list
            # doesn't undo the games they missed before (it used to delete
            # the row — "Mohan" removed from one list lost every no-show).

            # Only try real users if no proxy was deleted
            if rows_deleted == 0:
                clean_name = name.lstrip('@')

                # Username is unique within a rollcall, so try it first.
                cursor.execute(
                    f"SELECT user_id, first_name FROM users WHERE rollcall_id = {ph} AND username = {ph}",
                    (rollcall_id, clean_name)
                )
                _by_username = cursor.fetchone()
                cursor.execute(
                    f"DELETE FROM users WHERE rollcall_id = {ph} AND username = {ph}",
                    (rollcall_id, clean_name)
                )
                rows_deleted = cursor.rowcount
                if rows_deleted and _by_username:
                    removed_uid, removed_name = int(_by_username[0]), _by_username[1] or clean_name

                if rows_deleted == 0:
                    # Fall back to first_name — but only when it uniquely identifies one user.
                    cursor.execute(
                        f"SELECT user_id FROM users WHERE rollcall_id = {ph} AND first_name = {ph}",
                        (rollcall_id, clean_name)
                    )
                    matches = cursor.fetchall()
                    if len(matches) == 1:
                        uid = matches[0][0] if not isinstance(matches[0], dict) else matches[0]['user_id']
                        cursor.execute(
                            f"DELETE FROM users WHERE rollcall_id = {ph} AND user_id = {ph}",
                            (rollcall_id, uid)
                        )
                        rows_deleted = cursor.rowcount
                        if rows_deleted:
                            removed_uid, removed_name = int(uid), clean_name
                    elif len(matches) > 1:
                        logging.warning(
                            f"delete_user_by_name: '{clean_name}' matches {len(matches)} users in rollcall {rollcall_id}; refusing to delete"
                        )

            if rows_deleted:
                _log_vote(cursor, rollcall_id, removed_uid, removed_name, None, "removed")
                _webhook("vote.removed", rollcall_id=rollcall_id, data={"member": {"name": name}})
            return rows_deleted > 0

    except Exception as e:
        logging.exception(f"Error deleting user: {e}")
        return False


def delete_user_by_id(rollcall_id: int, user_id) -> bool:
    """Delete a real user (int user_id) or proxy user (str user_id) by exact id.
    Used by /set_status which knows the precise user from the in-memory cache."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            rows_deleted = 0
            if isinstance(user_id, int):
                cursor.execute(f"SELECT first_name FROM users WHERE rollcall_id = {ph} AND user_id = {ph}",
                               (rollcall_id, user_id))
                _row = cursor.fetchone()
                _gone_name = (_row[0] if not isinstance(_row, dict) else _row["first_name"]) if _row else ""
                cursor.execute(
                    f"DELETE FROM users WHERE rollcall_id = {ph} AND user_id = {ph}",
                    (rollcall_id, user_id)
                )
                rows_deleted = cursor.rowcount
            else:
                cursor.execute(
                    f"DELETE FROM proxy_users WHERE rollcall_id = {ph} AND name = {ph}",
                    (rollcall_id, str(user_id))
                )
                rows_deleted = cursor.rowcount
            if rows_deleted:
                _log_vote(cursor, rollcall_id, user_id,
                          _gone_name if isinstance(user_id, int) else str(user_id), None, "removed")
                _webhook("vote.removed", rollcall_id=rollcall_id,
                         data={"member": _member_ref(user_id)})
            return rows_deleted > 0
    except Exception as e:
        logging.exception(f"Error deleting user by id: {e}")
        return False

def close_db():
    """Close database connections"""
    global db_pool, db_conn
    
    if db_type == 'postgresql' and db_pool:
        db_pool.closeall()
        logging.info("PostgreSQL connection pool closed")
    elif db_type == 'sqlite' and db_conn:
        db_conn.close()
        logging.info("SQLite connection closed")


def increment_user_stat(chat_id: int, user_id: int, field: str) -> None:
    """Increment a single numeric field in user_stats."""
    if field not in VALID_USER_STAT_FIELDS:
        raise ValueError(f"Invalid stat field: {field}")
    try:
        with _cursor(commit=True) as cursor:
            if db_type == 'postgresql':
                cursor.execute(
                    """
                    INSERT INTO user_stats (chat_id, user_id, {field})
                    VALUES (%s, %s, 1)
                    ON CONFLICT (chat_id, user_id) DO UPDATE
                    SET {field} = user_stats.{field} + 1,
                        updated_at = CURRENT_TIMESTAMP
                    """.format(field=field),
                    (chat_id, user_id),
                )
            else:
                cursor.execute(
                    f"""
                    INSERT OR IGNORE INTO user_stats (chat_id, user_id)
                    VALUES (?, ?)
                    """,
                    (chat_id, user_id),
                )
                cursor.execute(
                    f"""
                    UPDATE user_stats
                    SET {field} = {field} + 1,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE chat_id = ? AND user_id = ?
                    """,
                    (chat_id, user_id),
                )
    except Exception as e:
        logging.exception(f"Error incrementing user stat {field}: {e}")

def increment_rollcall_stat(rollcall_id: int, field: str) -> None:
    """Increment a single numeric field in rollcall_stats."""
    if field not in VALID_ROLLCALL_STAT_FIELDS:
        raise ValueError(f"Invalid rollcall stat field: {field}")
    try:
        with _cursor(commit=True) as cursor:
            if db_type == 'postgresql':
                cursor.execute(
                    """
                    INSERT INTO rollcall_stats (rollcall_id, {field})
                    VALUES (%s, 1)
                    ON CONFLICT (rollcall_id) DO UPDATE
                    SET {field} = rollcall_stats.{field} + 1,
                        updated_at = CURRENT_TIMESTAMP
                    """.format(field=field),
                    (rollcall_id,),
                )
            else:
                cursor.execute(
                    f"""
                    INSERT OR IGNORE INTO rollcall_stats (rollcall_id)
                    VALUES (?)
                    """,
                    (rollcall_id,),
                )
                cursor.execute(
                    f"""
                    UPDATE rollcall_stats
                    SET {field} = {field} + 1,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE rollcall_id = ?
                    """,
                    (rollcall_id,),
                )
    except Exception as e:
        logging.exception(f"Error incrementing rollcall stat {field}: {e}")


def get_next_position(rollcall_id: int, status: str) -> int:
    """Return next position index across both users and proxy_users tables."""
    with _cursor() as cursor:
        if status == 'in':
            col = 'in_pos'
        elif status == 'out':
            col = 'out_pos'
        elif status == 'waitlist':
            col = 'wait_pos'
        else:
            return 0

        ph = '%s' if db_type == 'postgresql' else '?'

        cursor.execute(
            f"SELECT COALESCE(MAX({col}), 0) FROM users WHERE rollcall_id = {ph} AND status = {ph}",
            (rollcall_id, status)
        )
        max_real = int(cursor.fetchone()[0] or 0)

        cursor.execute(
            f"SELECT COALESCE(MAX({col}), 0) FROM proxy_users WHERE rollcall_id = {ph} AND status = {ph}",
            (rollcall_id, status)
        )
        max_proxy = int(cursor.fetchone()[0] or 0)

        return max(max_real, max_proxy) + 1



def get_templates(chatid: int) -> List[Dict]:
    """
    Get all templates for a chat.
    """
    try:
        with _cursor() as cursor:
            if db_type == "postgresql":
                cursor.execute(
                    "SELECT * FROM templates WHERE chatid = %s ORDER BY name ASC",
                    (chatid,),
                )
            else:
                cursor.execute(
                    "SELECT * FROM templates WHERE chatid = ? ORDER BY name ASC",
                    (chatid,),
                )
            rows = cursor.fetchall()
            if db_type == "postgresql":
                return [dict(r) for r in rows]
            else:
                return [dict(r) for r in rows]
    except Exception as e:
        logging.exception(f"Error getting templates: {e}")
        return []

def db_ping():
    """Lightweight database connectivity check."""
    conn = get_connection()
    cursor = None
    try:
        cursor = conn.cursor()

        if db_type == 'postgresql':
            cursor.execute("SELECT 1")
        else:
            cursor.execute("SELECT 1")

        cursor.fetchone()
        return True
    except Exception as e:
        logging.exception(f"Database ping failed: {e}")
        return False
    finally:
        if cursor:
            if cursor is not None:
                cursor.close()
        if db_type == 'postgresql' and conn:
            release_connection(conn)

def get_template(chatid: int, name: str) -> Optional[Dict]:
    """
    Get a single template for a chat by name.
    """
    try:
        with _cursor() as cursor:
            if db_type == "postgresql":
                cursor.execute(
                    "SELECT * FROM templates WHERE chatid = %s AND name = %s",
                    (chatid, name),
                )
            else:
                cursor.execute(
                    "SELECT * FROM templates WHERE chatid = ? AND name = ?",
                    (chatid, name),
                )
            row = cursor.fetchone()
            if row:
                if db_type == "postgresql":
                    return dict(row)
                else:
                    return dict(row)
            return None
    except Exception as e:
        logging.exception(f"Error getting template: {e}")
        return None


# ---------------------------------------------------------------------------
# Ghost tracking functions
# ---------------------------------------------------------------------------

def get_ghost_count(chat_id: int, user_id: int) -> int:
    """Return the ghost count for a user in a chat (0 if no record)."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"SELECT ghost_count FROM ghost_records WHERE chat_id = {ph} AND user_id = {ph}",
                (chat_id, user_id)
            )
            row = cursor.fetchone()
            return row[0] if row else 0
    except Exception as e:
        logging.exception(f"Error getting ghost count: {e}")
        return 0


def _guest_ghost_rows(cursor, chat_id: int, proxy_name: str) -> List[Dict]:
    """A guest's ghost_records rows, whatever the capitals: "Mohan" and
    "mohan" are one guest (the leaderboard and /absent_stats already fold
    them). Compared in Python — SQLite's LOWER() folds ASCII only."""
    ph = '%s' if db_type == 'postgresql' else '?'
    cursor.execute(
        f"SELECT id, proxy_name, ghost_count FROM ghost_records "
        f"WHERE chat_id = {ph} AND proxy_name IS NOT NULL", (chat_id,))
    want = (proxy_name or "").casefold()
    rows = [dict(r) for r in cursor.fetchall()]
    rows = [r for r in rows if (r["proxy_name"] or "").casefold() == want]
    # The row that takes a new mark or a forgive: the one with the most, then oldest.
    rows.sort(key=lambda r: (-(r["ghost_count"] or 0), r["id"]))
    return rows


def get_ghost_count_by_proxy_name(chat_id: int, proxy_name: str) -> int:
    """Return the ghost count for a guest in a chat (0 if no record),
    every capitalisation of the name together."""
    try:
        with _cursor() as cursor:
            return sum(int(r["ghost_count"] or 0)
                       for r in _guest_ghost_rows(cursor, chat_id, proxy_name))
    except Exception as e:
        logging.exception(f"Error getting ghost count by proxy name: {e}")
        return 0


def increment_ghost_count(chat_id: int, user_id: int, user_name: str, proxy_name: str = None) -> bool:
    """Increment ghost count for a user or proxy user, inserting a record if one does not exist.
    
    For proxy users (added via /sif), pass user_id=-1 and the proxy_name.
    """
    try:
        with _cursor(commit=True) as cursor:
            if proxy_name:
                # A guest already on record under other capitals keeps
                # that row ("mohan" marked after "Mohan" → Mohan's row).
                known = _guest_ghost_rows(cursor, chat_id, proxy_name)
                if known:
                    ph = '%s' if db_type == 'postgresql' else '?'
                    cursor.execute(
                        f"UPDATE ghost_records SET ghost_count = ghost_count + 1, user_name = {ph}, "
                        f"last_ghosted_at = CURRENT_TIMESTAMP WHERE id = {ph}",
                        (known[0]["proxy_name"], known[0]["id"]))   # the board keeps its spelling
                    logging.info(f"Incremented ghost count for guest {known[0]['proxy_name']} in chat {chat_id}")
                    return True
            if db_type == 'postgresql':
                if proxy_name:
                    cursor.execute(
                        """INSERT INTO ghost_records (chat_id, user_id, proxy_name, user_name, ghost_count, last_ghosted_at)
                           VALUES (%s, %s, %s, %s, 1, CURRENT_TIMESTAMP)
                           ON CONFLICT (chat_id, proxy_name) WHERE proxy_name IS NOT NULL DO UPDATE
                           SET ghost_count = ghost_records.ghost_count + 1,
                               user_name = EXCLUDED.user_name,
                               last_ghosted_at = CURRENT_TIMESTAMP""",
                        (chat_id, user_id, proxy_name, user_name)
                    )
                else:
                    cursor.execute(
                        """INSERT INTO ghost_records (chat_id, user_id, user_name, ghost_count, last_ghosted_at)
                           VALUES (%s, %s, %s, 1, CURRENT_TIMESTAMP)
                           ON CONFLICT (chat_id, user_id) WHERE proxy_name IS NULL DO UPDATE
                           SET ghost_count = ghost_records.ghost_count + 1,
                               user_name = EXCLUDED.user_name,
                               last_ghosted_at = CURRENT_TIMESTAMP""",
                        (chat_id, user_id, user_name)
                    )
            else:
                # SQLite: For proxy users, look up by proxy_name; for real users, look up by user_id
                if proxy_name:
                    cursor.execute(
                        "SELECT id, ghost_count FROM ghost_records WHERE chat_id = ? AND proxy_name = ?",
                        (chat_id, proxy_name)
                    )
                else:
                    cursor.execute(
                        "SELECT id, ghost_count FROM ghost_records WHERE chat_id = ? AND user_id = ?",
                        (chat_id, user_id)
                    )
                existing = cursor.fetchone()
                if existing:
                    if proxy_name:
                        cursor.execute(
                            """UPDATE ghost_records SET ghost_count = ghost_count + 1, user_name = ?, last_ghosted_at = CURRENT_TIMESTAMP
                               WHERE chat_id = ? AND proxy_name = ?""",
                            (user_name, chat_id, proxy_name)
                        )
                    else:
                        cursor.execute(
                            """UPDATE ghost_records SET ghost_count = ghost_count + 1, user_name = ?, last_ghosted_at = CURRENT_TIMESTAMP
                               WHERE chat_id = ? AND user_id = ?""",
                            (user_name, chat_id, user_id)
                        )
                else:
                    cursor.execute(
                        """INSERT INTO ghost_records (chat_id, user_id, proxy_name, user_name, ghost_count, last_ghosted_at)
                           VALUES (?, ?, ?, ?, 1, CURRENT_TIMESTAMP)""",
                        (chat_id, user_id, proxy_name, user_name)
                    )
            logging.info(f"Incremented ghost count for user {user_id}/{proxy_name} in chat {chat_id}")
            return True
    except Exception as e:
        logging.exception(f"Error incrementing ghost count: {e}")
        return False


def reset_ghost_count(chat_id: int, user_id: int, proxy_name: str = None) -> bool:
    """Reset ghost count to 0 for a user or proxy user (admin clear).

    For proxy users, pass user_id=-1 and the proxy_name.
    """
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            if proxy_name:
                for r in _guest_ghost_rows(cursor, chat_id, proxy_name):
                    cursor.execute(
                        f"UPDATE ghost_records SET ghost_count = 0, last_ghosted_at = NULL WHERE id = {ph}",
                        (r["id"],))
            else:
                cursor.execute(
                    f"UPDATE ghost_records SET ghost_count = 0, last_ghosted_at = NULL WHERE chat_id = {ph} AND user_id = {ph}",
                    (chat_id, user_id)
                )
            logging.info(f"Reset ghost count for user {user_id}/{proxy_name} in chat {chat_id}")
            return True
    except Exception as e:
        logging.exception(f"Error resetting ghost count: {e}")
        return False


def reset_all_ghost_counts(chat_id: int) -> bool:
    """Reset every no-show count in a chat (admin "clear all") — members,
    guests and names merged into either."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute("UPDATE ghost_records SET ghost_count = 0, last_ghosted_at = NULL "
                           f"WHERE chat_id = {ph} AND ghost_count > 0", (chat_id,))
            return True
    except Exception:
        logging.exception("Error resetting ghost counts for chat %s", chat_id)
        return False


def decrement_ghost_count(chat_id: int, user_id: int, proxy_name: str = None) -> bool:
    """Decrement ghost count by 1, floored at 0. No-op if no record exists.

    Called from the /mark_absent finalize step for every IN user who was NOT
    selected as a ghost — i.e. they actually attended. The count never goes
    negative; when it lands at 0, last_ghosted_at is cleared too so the
    leaderboard and reconf threshold treat them as fresh.
    """
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            sql = (
                "UPDATE ghost_records SET "
                "ghost_count = CASE WHEN ghost_count > 0 THEN ghost_count - 1 ELSE 0 END, "
                "last_ghosted_at = CASE WHEN ghost_count > 1 THEN last_ghosted_at ELSE NULL END "
                f"WHERE chat_id = {ph} AND "
            )
            if proxy_name:
                # One forgive, on the row with the most (any capitals) —
                # an exact-name match missed "Mohan"'s row for "mohan".
                rows = [r for r in _guest_ghost_rows(cursor, chat_id, proxy_name)
                        if (r["ghost_count"] or 0) > 0]
                if rows:
                    cursor.execute(sql + f"id = {ph}", (chat_id, rows[0]["id"]))
            else:
                cursor.execute(sql + f"user_id = {ph}", (chat_id, user_id))
            return True
    except Exception as e:
        logging.exception(f"Error decrementing ghost count: {e}")
        return False


def reverse_ghosts_on_cancelled_rollcalls() -> List[Dict]:
    """Undo ghost marks recorded against games that were cancelled.

    Until 2026-10-29 a cancelled game was still offered for no-show review,
    so an admin could mark someone a no-show for a game nobody played. That
    put +1 on their ghost_records count (the 👻 leaderboard and the
    reconfirm prompt); "games played" was never affected, because it already
    excludes cancelled games.

    Each event is reversed once: its claim row in system_config and the
    decrement commit in ONE transaction, so a crash can neither double-count
    nor lose the claim. The ghost_events row itself is kept — per-game
    history is never deleted, and cancelled games are excluded wherever it is
    read. Returns the events reversed this call (empty on every later boot).
    """
    reversed_rows: List[Dict] = []
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            t = 'TRUE' if db_type == 'postgresql' else '1'
            cursor.execute(f"""
                SELECT ge.id, ge.chat_id, ge.user_id, ge.proxy_name, ge.user_name, ge.rollcall_id
                FROM ghost_events ge JOIN rollcalls r ON r.id = ge.rollcall_id
                WHERE COALESCE(r.is_cancelled, {'FALSE' if db_type == 'postgresql' else '0'}) = {t}
                ORDER BY ge.id
            """)
            events = [dict(row) for row in cursor.fetchall()]
            for ev in events:
                key = f"ghost_cancel_reversed:{ev['id']}"
                if db_type == 'postgresql':
                    cursor.execute(
                        f"INSERT INTO system_config (key, value) VALUES ({ph}, {ph}) "
                        f"ON CONFLICT (key) DO NOTHING", (key, str(ev['rollcall_id'])))
                else:
                    cursor.execute(
                        f"INSERT OR IGNORE INTO system_config (key, value) VALUES ({ph}, {ph})",
                        (key, str(ev['rollcall_id'])))
                if cursor.rowcount != 1:
                    continue        # already reversed on an earlier boot
                where = (f"proxy_name = {ph}", ev['proxy_name']) if ev['proxy_name'] \
                    else (f"user_id = {ph}", ev['user_id'])
                cursor.execute(
                    "UPDATE ghost_records SET "
                    "ghost_count = CASE WHEN ghost_count > 0 THEN ghost_count - 1 ELSE 0 END, "
                    "last_ghosted_at = CASE WHEN ghost_count > 1 THEN last_ghosted_at ELSE NULL END "
                    f"WHERE chat_id = {ph} AND {where[0]}", (ev['chat_id'], where[1]))
                reversed_rows.append(ev)
    except Exception:
        logging.exception("reverse_ghosts_on_cancelled_rollcalls failed")
        return []
    return reversed_rows


def get_ghost_leaderboard(chat_id: int) -> List[Dict]:
    """Return all users with ghost_count > 0 for a chat, combined across
    any merged identity aliases (ghost_count summed, last_ghosted_at is the
    most recent across the group), sorted descending."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"""SELECT user_id, proxy_name, user_name, ghost_count, last_ghosted_at
                    FROM ghost_records
                    WHERE chat_id = {ph} AND ghost_count > 0""",
                (chat_id,)
            )
            raw_rows = [dict(row) for row in cursor.fetchall()]

        from services import identity as identity_svc
        # Batch-fetched once instead of one get_identity_link query per
        # proxy row below (real-user rows are already O(1) in-memory via
        # resolve_canonical's early return) — see get_canonical_map.
        canonical_map = identity_svc.get_canonical_map(chat_id)
        collapsed: Dict[tuple, Dict] = {}
        for row in raw_rows:
            is_proxy = row.get('proxy_name') is not None
            canonical = (canonical_map.get((row['proxy_name'] or '').lower(),
                                            {"kind": "proxy", "user_id": None, "proxy_name": row['proxy_name']})
                         if is_proxy
                         else identity_svc.resolve_canonical(chat_id, user_id=row['user_id']))
            if canonical['kind'] == 'user':
                key = ('user', canonical['user_id'])
            else:
                key = ('proxy', (canonical['proxy_name'] or '').lower())

            if key not in collapsed:
                collapsed[key] = {
                    'user_id': canonical['user_id'] if canonical['kind'] == 'user' else -1,
                    'proxy_name': canonical['proxy_name'],
                    'user_name': None,
                    'ghost_count': 0,
                    'last_ghosted_at': None,
                }
            bucket = collapsed[key]
            bucket['ghost_count'] += row.get('ghost_count') or 0
            last = row.get('last_ghosted_at')
            if last and (bucket['last_ghosted_at'] is None or last > bucket['last_ghosted_at']):
                bucket['last_ghosted_at'] = last
            # Prefer the canonical identity's OWN row's stored name over an
            # alias's — only fall back to a synthesized name below if the
            # canonical never had its own ghost_records row (it only exists
            # in this leaderboard because an alias points at it).
            is_canonical_own_row = (
                (canonical['kind'] == 'user' and not is_proxy and row['user_id'] == canonical['user_id'])
                or (canonical['kind'] == 'proxy' and is_proxy
                    and (row['proxy_name'] or '').lower() == (canonical['proxy_name'] or '').lower())
            )
            if row.get('user_name') and (bucket['user_name'] is None or is_canonical_own_row):
                bucket['user_name'] = row['user_name']

        result = list(collapsed.values())
        for bucket in result:
            if bucket['proxy_name'] or not bucket['user_name']:   # a guest is their leading name
                bucket['user_name'] = (bucket['proxy_name'] if bucket['proxy_name']
                                        else _member_display_name(chat_id, bucket['user_id']))
        result.sort(key=lambda r: (r['ghost_count'] or 0, r['last_ghosted_at'] or ''), reverse=True)
        return result
    except Exception as e:
        logging.exception(f"Error getting ghost leaderboard: {e}")
        return []


def get_identity_link(chat_id: int, alias_proxy_name: str) -> Optional[Dict]:
    """The active 'linked' row for this alias (case-insensitive), or None
    if this proxy name isn't currently merged into anything."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"""SELECT * FROM identity_links
                    WHERE chat_id = {ph} AND LOWER(alias_proxy_name) = LOWER({ph}) AND status = 'linked'""",
                (chat_id, alias_proxy_name)
            )
            row = cursor.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logging.exception(f"Error getting identity link: {e}")
        return None


def get_links_by_canonical(chat_id: int, canonical_user_id: int = None,
                            canonical_proxy_name: str = None) -> List[Dict]:
    """Every active 'linked' row whose canonical target is this identity —
    i.e. every alias currently pointing here."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            if canonical_user_id is not None:
                cursor.execute(
                    f"""SELECT * FROM identity_links
                        WHERE chat_id = {ph} AND canonical_user_id = {ph} AND status = 'linked'""",
                    (chat_id, canonical_user_id)
                )
            else:
                cursor.execute(
                    f"""SELECT * FROM identity_links
                        WHERE chat_id = {ph} AND LOWER(canonical_proxy_name) = LOWER({ph}) AND status = 'linked'""",
                    (chat_id, canonical_proxy_name or "")
                )
            return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logging.exception(f"Error getting links by canonical: {e}")
        return []


def _upsert_identity_link_tx(cursor, chat_id: int, alias_proxy_name: str, *,
                              canonical_user_id: int = None,
                              canonical_proxy_name: str = None,
                              created_by: int = None, created_by_name: str = None) -> Dict:
    """Cursor-level body of upsert_identity_link — shared with
    merge_identity_link so the upsert and its repoint cascade can share one
    transaction. Caller owns the connection/commit."""
    if db_type == 'postgresql':
        cursor.execute(
            """INSERT INTO identity_links
                   (chat_id, alias_proxy_name, canonical_user_id, canonical_proxy_name,
                    status, created_by, created_by_name, created_at)
               VALUES (%s, %s, %s, %s, 'linked', %s, %s, CURRENT_TIMESTAMP)
               ON CONFLICT (chat_id, LOWER(alias_proxy_name)) WHERE status = 'linked'
               DO UPDATE SET canonical_user_id = EXCLUDED.canonical_user_id,
                             canonical_proxy_name = EXCLUDED.canonical_proxy_name,
                             created_by = EXCLUDED.created_by,
                             created_by_name = EXCLUDED.created_by_name,
                             created_at = CURRENT_TIMESTAMP
               RETURNING *""",
            (chat_id, alias_proxy_name, canonical_user_id, canonical_proxy_name,
             created_by, created_by_name)
        )
        return dict(cursor.fetchone())
    else:
        cursor.execute(
            "SELECT id FROM identity_links WHERE chat_id = ? AND LOWER(alias_proxy_name) = LOWER(?) AND status = 'linked'",
            (chat_id, alias_proxy_name)
        )
        existing = cursor.fetchone()
        if existing:
            cursor.execute(
                """UPDATE identity_links
                   SET canonical_user_id = ?, canonical_proxy_name = ?,
                       created_by = ?, created_by_name = ?, created_at = CURRENT_TIMESTAMP
                   WHERE id = ?""",
                (canonical_user_id, canonical_proxy_name, created_by, created_by_name, existing["id"])
            )
        else:
            cursor.execute(
                """INSERT INTO identity_links
                       (chat_id, alias_proxy_name, canonical_user_id, canonical_proxy_name,
                        status, created_by, created_by_name, created_at)
                   VALUES (?, ?, ?, ?, 'linked', ?, ?, CURRENT_TIMESTAMP)""",
                (chat_id, alias_proxy_name, canonical_user_id, canonical_proxy_name,
                 created_by, created_by_name)
            )
        cursor.execute(
            "SELECT * FROM identity_links WHERE chat_id = ? AND LOWER(alias_proxy_name) = LOWER(?) AND status = 'linked'",
            (chat_id, alias_proxy_name)
        )
        return dict(cursor.fetchone())


def upsert_identity_link(chat_id: int, alias_proxy_name: str, *,
                          canonical_user_id: int = None,
                          canonical_proxy_name: str = None,
                          created_by: int = None, created_by_name: str = None) -> Dict:
    """Create (or repoint, if already linked) the active link for this
    alias. Exactly one of canonical_user_id/canonical_proxy_name should be
    given — enforced by services/identity.py, not here."""
    try:
        with _cursor(commit=True) as cursor:
            return _upsert_identity_link_tx(
                cursor, chat_id, alias_proxy_name,
                canonical_user_id=canonical_user_id, canonical_proxy_name=canonical_proxy_name,
                created_by=created_by, created_by_name=created_by_name,
            )
    except Exception:
        logging.exception("upsert_identity_link failed")
        raise


def _repoint_links_tx(cursor, chat_id: int, from_proxy_name: str, *,
                       to_user_id: int = None, to_proxy_name: str = None) -> int:
    """Cursor-level body of repoint_links — shared with merge_identity_link.
    Caller owns the connection/commit."""
    ph = '%s' if db_type == 'postgresql' else '?'
    cursor.execute(
        f"""UPDATE identity_links
            SET canonical_user_id = {ph}, canonical_proxy_name = {ph}
            WHERE chat_id = {ph} AND status = 'linked'
              AND LOWER(canonical_proxy_name) = LOWER({ph})""",
        (to_user_id, to_proxy_name, chat_id, from_proxy_name)
    )
    return cursor.rowcount or 0


def repoint_links(chat_id: int, from_proxy_name: str, *,
                   to_user_id: int = None, to_proxy_name: str = None) -> int:
    """Cascade step: repoint every active alias currently targeting
    from_proxy_name (i.e. from_proxy_name was itself a merge target with
    its own aliases) to the new final target. Returns rows affected."""
    try:
        with _cursor(commit=True) as cursor:
            return _repoint_links_tx(cursor, chat_id, from_proxy_name,
                                      to_user_id=to_user_id, to_proxy_name=to_proxy_name)
    except Exception:
        logging.exception("repoint_links failed")
        raise


def merge_identity_link(chat_id: int, alias_proxy_name: str, *,
                         canonical_user_id: int = None, canonical_proxy_name: str = None,
                         created_by: int = None, created_by_name: str = None) -> Dict:
    """Atomic upsert + repoint-cascade for services.identity.link_identities.

    upsert_identity_link and repoint_links used to be called back to back as
    two independently-committed writes. A crash between them left
    alias_proxy_name correctly pointed at the new canonical target but its
    OWN former aliases still pointing at alias_proxy_name — a stale 2-hop
    chain, since every read site (resolve_canonical, get_canonical_map) only
    does a single-hop lookup. Doing both writes on one cursor with one
    commit means they land together or not at all.

    Returns the new/updated link row for alias_proxy_name itself (same
    shape as upsert_identity_link)."""
    try:
        with _cursor(commit=True) as cursor:
            result = _upsert_identity_link_tx(
                cursor, chat_id, alias_proxy_name,
                canonical_user_id=canonical_user_id, canonical_proxy_name=canonical_proxy_name,
                created_by=created_by, created_by_name=created_by_name,
            )
            _repoint_links_tx(cursor, chat_id, alias_proxy_name,
                               to_user_id=canonical_user_id, to_proxy_name=canonical_proxy_name)
            return result
    except Exception:
        logging.exception("merge_identity_link failed")
        raise


def delete_identity_link(chat_id: int, alias_proxy_name: str) -> bool:
    """Unmerge: delete this alias's active link row. Returns True if a row
    was deleted, False if it wasn't linked to begin with."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"""DELETE FROM identity_links
                    WHERE chat_id = {ph} AND LOWER(alias_proxy_name) = LOWER({ph}) AND status = 'linked'""",
                (chat_id, alias_proxy_name)
            )
            return (cursor.rowcount or 0) > 0
    except Exception:
        logging.exception("delete_identity_link failed")
        raise


def discard_identity_name(chat_id: int, alias_proxy_name: str, *,
                           created_by: int = None, created_by_name: str = None,
                           status: str = 'discarded') -> None:
    """Retire a proxy name from the merge review queue without touching its
    historical proxy_users rows (past attendance isn't deleted, just hidden
    from future merge bookkeeping). Idempotent. Reversible via
    undiscard_identity_name(status=...).

    Two terminal statuses share this row shape:
      'discarded'  — invalid/garbage (a stray "2" or "]" from a typo'd
                     /sif). Hidden from suggestions, the merge picker, and
                     the identities list entirely.
      'standalone' — a REAL one-off person with no Telegram account. Also
                     out of the review queue, but deliberately still a
                     canonical identity: it stays in the identities list and
                     stays eligible as a merge *target*, so when a similar
                     name turns up months later it can be folded into this
                     one instead of starting a fresh unmatched name.

    Neither status is covered by the partial unique indexes (which only
    constrain 'linked' and 'dismissed'), so idempotency is enforced by the
    SELECT-then-INSERT below."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"""SELECT id FROM identity_links
                    WHERE chat_id = {ph} AND LOWER(alias_proxy_name) = LOWER({ph}) AND status = {ph}""",
                (chat_id, alias_proxy_name, status)
            )
            if cursor.fetchone() is not None:
                return
            cursor.execute(
                f"""INSERT INTO identity_links
                        (chat_id, alias_proxy_name, canonical_user_id, canonical_proxy_name,
                         status, created_by, created_by_name, created_at)
                    VALUES ({ph}, {ph}, NULL, NULL, {ph}, {ph}, {ph}, CURRENT_TIMESTAMP)""",
                (chat_id, alias_proxy_name, status, created_by, created_by_name)
            )
    except Exception:
        logging.exception("discard_identity_name failed (status=%s)", status)
        raise


def undiscard_identity_name(chat_id: int, alias_proxy_name: str, *,
                             status: str = 'discarded') -> bool:
    """Reverse discard_identity_name for the given terminal status
    ('discarded' or 'standalone'). Returns True if a row was removed."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"""DELETE FROM identity_links
                    WHERE chat_id = {ph} AND LOWER(alias_proxy_name) = LOWER({ph}) AND status = {ph}""",
                (chat_id, alias_proxy_name, status)
            )
            return (cursor.rowcount or 0) > 0
    except Exception:
        logging.exception("undiscard_identity_name failed (status=%s)", status)
        raise


def list_identity_links(chat_id: int, status: str = 'linked') -> List[Dict]:
    """All rows for a chat with the given status."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"SELECT * FROM identity_links WHERE chat_id = {ph} AND status = {ph}",
                (chat_id, status)
            )
            return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logging.exception(f"Error listing identity links: {e}")
        return []


def insert_dismissed_suggestion(chat_id: int, alias_proxy_name: str, *,
                                 candidate_user_id: int = None,
                                 candidate_proxy_name: str = None,
                                 created_by: int = None, created_by_name: str = None) -> None:
    """Record that this specific (alias, candidate) pairing was reviewed and
    rejected, so list_suggestions doesn't keep proposing it. Idempotent —
    a repeat dismissal of the same pair is a silent no-op."""
    try:
        with _cursor(commit=True) as cursor:
            if db_type == 'postgresql':
                cursor.execute(
                    """INSERT INTO identity_links
                           (chat_id, alias_proxy_name, canonical_user_id, canonical_proxy_name,
                            status, created_by, created_by_name, created_at)
                       VALUES (%s, %s, %s, %s, 'dismissed', %s, %s, CURRENT_TIMESTAMP)
                       ON CONFLICT (chat_id, LOWER(alias_proxy_name),
                                    COALESCE(CAST(canonical_user_id AS TEXT), LOWER(canonical_proxy_name)))
                       WHERE status = 'dismissed' DO NOTHING""",
                    (chat_id, alias_proxy_name, candidate_user_id, candidate_proxy_name,
                     created_by, created_by_name)
                )
            else:
                cursor.execute(
                    """SELECT id FROM identity_links
                       WHERE chat_id = ? AND LOWER(alias_proxy_name) = LOWER(?) AND status = 'dismissed'
                         AND COALESCE(CAST(canonical_user_id AS TEXT), LOWER(canonical_proxy_name))
                             = COALESCE(?, LOWER(?))""",
                    (chat_id, alias_proxy_name,
                     str(candidate_user_id) if candidate_user_id is not None else None,
                     candidate_proxy_name)
                )
                if cursor.fetchone() is None:
                    cursor.execute(
                        """INSERT INTO identity_links
                               (chat_id, alias_proxy_name, canonical_user_id, canonical_proxy_name,
                                status, created_by, created_by_name, created_at)
                           VALUES (?, ?, ?, ?, 'dismissed', ?, ?, CURRENT_TIMESTAMP)""",
                        (chat_id, alias_proxy_name, candidate_user_id, candidate_proxy_name,
                         created_by, created_by_name)
                    )
    except Exception:
        logging.exception("insert_dismissed_suggestion failed")
        raise


def get_all_proxy_names(chat_id: int) -> List[str]:
    """Every distinct proxy name ever recorded in this chat (active or
    ended rollcalls) — powers the merge picker and suggestion engine.
    (find_proxy_in_chat only checks existence of ONE specific name;
    get_group_attendance_totals only returns a COUNT — neither returns
    the actual name list.)"""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"""SELECT DISTINCT pu.name FROM proxy_users pu
                    JOIN rollcalls r ON pu.rollcall_id = r.id
                    WHERE r.chat_id = {ph}
                    ORDER BY pu.name""",
                (chat_id,)
            )
            return [row["name"] for row in cursor.fetchall()]
    except Exception as e:
        logging.exception(f"Error getting all proxy names: {e}")
        return []


def _ts_str(value):
    """Normalise a timestamp column to SQLite's 'YYYY-MM-DD HH:MM:SS' text form.

    Postgres returns real datetime objects for TIMESTAMP columns while SQLite
    hands back the stored string. Callers here are typed/documented as str --
    notably WebIdentityItem.proxy_last_seen, which pydantic rejects outright
    when handed a datetime. The format is lexicographically ordered, so the
    '>' comparisons callers do on these values stay chronologically correct.
    """
    if value is None or isinstance(value, str):
        return value
    try:
        return value.strftime("%Y-%m-%d %H:%M:%S")
    except AttributeError:
        return str(value)


def get_proxy_name_activity(chat_id: int) -> Dict[str, Dict]:
    """One grouped query: every proxy name's session count + last-seen
    timestamp for a chat. Covers active AND ended rollcalls (unlike
    get_proxy_stats, which filters to ended-only) — a name used only in
    the currently-open session should still show up, not be invisible
    until the session ends. Powers the merge panel's recency/frequency
    sort. Returns {name: {"count": int, "last_seen": str|None}}."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"""SELECT pu.name AS name, COUNT(*) AS cnt, MAX(pu.updated_at) AS last_seen
                    FROM proxy_users pu
                    JOIN rollcalls r ON pu.rollcall_id = r.id
                    WHERE r.chat_id = {ph}
                    GROUP BY pu.name""",
                (chat_id,)
            )
            return {row["name"]: {"count": int(row["cnt"] or 0),
                                  "last_seen": _ts_str(row["last_seen"])}
                    for row in cursor.fetchall()}
    except Exception as e:
        logging.exception(f"Error getting proxy name activity: {e}")
        return {}


def get_user_ghost_count_by_name(chat_id: int, user_name: str) -> Optional[Dict]:
    """Find a ghost record by user_name or proxy_name for a chat (for admin /clear_absent by name)."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"SELECT user_id, proxy_name, user_name, ghost_count FROM ghost_records WHERE chat_id = {ph}",
                (chat_id,)
            )
            # Any capitals; a guest's rows under several capitalisations
            # report their total (reset_ghost_count clears them all).
            # An exact match wins, as before (a member and a guest can share
            # a name); then any capitals.
            want = (user_name or "").casefold()
            rows = [dict(r) for r in cursor.fetchall()]
            hits = ([r for r in rows if user_name in (r["user_name"], r["proxy_name"])]
                    or [r for r in rows if (r["user_name"] or "").casefold() == want
                        or (r["proxy_name"] or "").casefold() == want])
            if not hits:
                return None
            hit = hits[0]
            if hit["proxy_name"]:
                same = [r for r in rows
                        if (r["proxy_name"] or "").casefold() == hit["proxy_name"].casefold()]
                return {**hit, "ghost_count": sum(int(r["ghost_count"] or 0) for r in same)}
            return hit
    except Exception as e:
        logging.exception(f"Error looking up ghost record by name: {e}")
        return None


def mark_rollcall_absent_done(rollcall_id: int) -> bool:
    """Mark a rollcall's absent selection as completed."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            val = True if db_type == 'postgresql' else 1
            cursor.execute(
                f"UPDATE rollcalls SET absent_marked = {ph} WHERE id = {ph}",
                (val, rollcall_id)
            )
            logging.info(f"Marked rollcall {rollcall_id} absent_marked=True")
            return True
    except Exception as e:
        logging.exception(f"Error marking rollcall absent done: {e}")
        return False


def get_unprocessed_rollcalls(chat_id: int, days: int = 30) -> List[Dict]:
    """
    Return ended roll calls that still need absent marking:
      - is_active = FALSE (ended)
      - not cancelled — a game that never happened has no no-shows, and
        auto-forgive treating it as "everyone attended" would wipe real
        absences. Excluded here so /mark_absent, the web review panel and
        auto-forgive all agree, including for sessions cancelled long ago.
      - absent_marked = FALSE (not yet processed)
      - ended_at within the last `days` days
      - had at least one user with status='in'
    """
    try:
        with _cursor() as cursor:
            if db_type == 'postgresql':
                cursor.execute(
                    """SELECT r.id, r.title, r.ended_at
                       FROM rollcalls r
                       WHERE r.chat_id = %s
                         AND r.is_active = FALSE
                         AND r.absent_marked = FALSE
                         AND COALESCE(r.is_cancelled, FALSE) = FALSE
                         AND r.ended_at >= NOW() - (%s * INTERVAL '1 day')
                         AND EXISTS (
                             SELECT 1 FROM users u
                             WHERE u.rollcall_id = r.id AND u.status = 'in'
                         )
                       ORDER BY r.ended_at DESC""",
                    (chat_id, days)
                )
            else:
                cursor.execute(
                    """SELECT r.id, r.title, r.ended_at
                       FROM rollcalls r
                       WHERE r.chat_id = ?
                         AND r.is_active = 0
                         AND r.absent_marked = 0
                         AND COALESCE(r.is_cancelled, 0) = 0
                         AND r.ended_at >= datetime('now', ? || ' days')
                         AND EXISTS (
                             SELECT 1 FROM users u
                             WHERE u.rollcall_id = r.id AND u.status = 'in'
                         )
                       ORDER BY r.ended_at DESC""",
                    (chat_id, f'-{days}')
                )
            return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logging.exception(f"Error getting unprocessed rollcalls: {e}")
        return []


def add_ghost_event(rollcall_id: int, chat_id: int, user_id: int = None, user_name: str = None, proxy_name: str = None) -> bool:
    """Record an individual ghost event for audit trail."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"""INSERT INTO ghost_events (rollcall_id, chat_id, user_id, proxy_name, user_name)
                    VALUES ({ph}, {ph}, {ph}, {ph}, {ph})""",
                (rollcall_id, chat_id, user_id, proxy_name, user_name)
            )
            return True
    except Exception as e:
        logging.exception(f"Error adding ghost event: {e}")
        return False


def delete_ghost_event(rollcall_id: int, user_id: int = None, proxy_name: str = None) -> bool:
    """Take one person's no-show off one game (services.ghost.unmark)."""
    with _cursor(commit=True) as cursor:
        ph = '%s' if db_type == 'postgresql' else '?'
        who, val = ("proxy_name", proxy_name) if proxy_name is not None else ("user_id", user_id)
        cursor.execute(f"DELETE FROM ghost_events WHERE rollcall_id = {ph} AND {who} = {ph}",
                       (rollcall_id, val))
        return cursor.rowcount > 0


def get_ghost_event_identities(rollcall_id: int) -> set:
    """Who is already recorded a no-show for this game: user ids (int) and
    guest names (str) — services.ghost.recorded."""
    with _cursor() as cursor:
        ph = '%s' if db_type == 'postgresql' else '?'
        cursor.execute(
            f"SELECT user_id, proxy_name FROM ghost_events WHERE rollcall_id = {ph}",
            (rollcall_id,),
        )
        out = set()
        for row in cursor.fetchall():
            if row["proxy_name"] is not None:
                out.add(row["proxy_name"])
            elif row["user_id"] is not None:
                out.add(int(row["user_id"]))
        return out


def get_rollcall_in_users(rollcall_id: int) -> List[Dict]:
    """Return all users (real + proxy) with status='in' for a given rollcall.

    Real users (signed in via /in or the panel) have an integer ``user_id``.
    Proxy users (added via /sif) have ``user_id=None`` and a ``proxy_name`` key.
    """
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'

            # Real Telegram users
            cursor.execute(
                f"""SELECT user_id, first_name, username
                    FROM users
                    WHERE rollcall_id = {ph} AND status = 'in'
                    ORDER BY in_pos ASC""",
                (rollcall_id,)
            )
            real_rows = [dict(row) for row in cursor.fetchall()]

            # Proxy users added via /sif (no Telegram user_id)
            cursor.execute(
                f"""SELECT name, proxy_owner_id
                    FROM proxy_users
                    WHERE rollcall_id = {ph} AND status = 'in'
                    ORDER BY in_pos ASC""",
                (rollcall_id,)
            )
            proxy_rows = [
                {'user_id': None, 'first_name': row['name'], 'username': None,
                 'proxy_name': row['name'], 'proxy_owner_id': row['proxy_owner_id']}
                for row in cursor.fetchall()
            ]

            return real_rows + proxy_rows
    except Exception as e:
        logging.exception(f"Error getting rollcall IN users: {e}")
        return []


def get_list_entry(rollcall_id: int, *, user_id: Optional[int] = None, name: Optional[str] = None) -> Optional[Dict]:
    """One person's row on a rollcall, whatever list they are on: {name,
    status, comment, proxy_owner_id}. A guest is matched in any capitals."""
    p = ph()
    with _cursor() as cursor:
        if user_id is not None:
            cursor.execute(f"SELECT first_name AS name, status, comment FROM users "
                           f"WHERE rollcall_id = {p} AND user_id = {p}", (rollcall_id, user_id))
            row = cursor.fetchone()
            return dict(row) if row else None
        cursor.execute(f"SELECT name, status, comment, proxy_owner_id FROM proxy_users WHERE rollcall_id = {p}",
                       (rollcall_id,))
        rows = [dict(r) for r in cursor.fetchall()]
    want = (name or "").casefold()
    return next((r for r in rows if r["name"] == name), None) or next(
        (r for r in rows if r["name"].casefold() == want), None)


def get_rollcall_out_users(rollcall_id: int) -> List[Dict]:
    """Return all users (real + proxy) with status='out' for a given rollcall.

    Same shape as get_rollcall_in_users. Ghost review needs these because a
    no-show is not always someone who stayed IN: dropping to OUT so late that
    no replacement could be arranged is the case admins actually want to
    record, and nothing in the IN list can see it.
    """
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'

            cursor.execute(
                f"""SELECT user_id, first_name, username
                    FROM users
                    WHERE rollcall_id = {ph} AND status = 'out'""",
                (rollcall_id,)
            )
            real_rows = [dict(row) for row in cursor.fetchall()]

            cursor.execute(
                f"""SELECT name, proxy_owner_id
                    FROM proxy_users
                    WHERE rollcall_id = {ph} AND status = 'out'""",
                (rollcall_id,)
            )
            proxy_rows = [
                {'user_id': None, 'first_name': row['name'], 'username': None,
                 'proxy_name': row['name'], 'proxy_owner_id': row['proxy_owner_id']}
                for row in cursor.fetchall()
            ]

            return real_rows + proxy_rows
    except Exception as e:
        logging.exception(f"Error getting rollcall OUT users: {e}")
        return []


# Ghost selection persistence: save/load selections to DB
def save_ghost_selections(chat_id: int, rc_db_id: int, selected_ids: set) -> bool:
    """Save ghost selections to database for crash recovery"""
    try:
        with _cursor(commit=True) as cursor:
            ph = "%s" if db_type == 'postgresql' else "?"
            ts = "NOW()" if db_type == 'postgresql' else "CURRENT_TIMESTAMP"
        
            # Upsert selections
            cursor.execute(
                f"""INSERT INTO ghost_selections (chat_id, rc_db_id, selected_ids, updated_at)
                   VALUES ({ph}, {ph}, {ph}, {ts})
                   ON CONFLICT (chat_id, rc_db_id) 
                   DO UPDATE SET selected_ids = {ph}, updated_at = {ts}""",
                (chat_id, rc_db_id, json.dumps(list(selected_ids)), json.dumps(list(selected_ids)))
            )
            return True
    except Exception as e:
        logging.exception(f"Error saving ghost selections: {e}")
        return False


def load_ghost_selections(chat_id: int, rc_db_id: int) -> Optional[set]:
    """Load ghost selections from database for crash recovery"""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == 'postgresql' else "?"
        
            cursor.execute(
                f"""SELECT selected_ids FROM ghost_selections 
                   WHERE chat_id = {ph} AND rc_db_id = {ph}""",
                (chat_id, rc_db_id)
            )
            row = cursor.fetchone()
            if row and row['selected_ids']:
                raw = row['selected_ids']
                # selected_ids is jsonb on Postgres, which psycopg2 has already
                # deserialised into a list by this point; on SQLite it is TEXT
                # and still needs decoding. json.loads(list) raises, and the
                # except below would swallow it into a silent "no selections".
                ids = raw if isinstance(raw, (list, tuple)) else json.loads(raw)
                return set(ids)
            return None
    except Exception as e:
        logging.exception(f"Error loading ghost selections: {e}")
        return None


def create_ghost_selections_table() -> None:
    """Create ghost_selections table if not exists"""
    try:
        with _cursor(commit=True) as cursor:
            if db_type == 'postgresql':
                cursor.execute("""CREATE TABLE IF NOT EXISTS ghost_selections (
                    chat_id BIGINT NOT NULL,
                    rc_db_id INTEGER NOT NULL,
                    selected_ids JSONB DEFAULT '[]',
                    updated_at TIMESTAMP DEFAULT NOW(),
                    PRIMARY KEY (chat_id, rc_db_id)
                )""")
            else:
                cursor.execute("""CREATE TABLE IF NOT EXISTS ghost_selections (
                    chat_id INTEGER NOT NULL,
                    rc_db_id INTEGER NOT NULL,
                    selected_ids TEXT DEFAULT '[]',
                    updated_at TIMESTAMP,
                    PRIMARY KEY (chat_id, rc_db_id)
                )""")
    except Exception as e:
        logging.exception(f"Error creating ghost_selections table: {e}")


def get_streaks_for(chat_id: int, user_ids=(), proxy_names=()) -> Dict:
    """{current_streak, best_streak} for one person, computed from game history.

    A streak is consecutive COMPLETED games of this group that the person
    PLAYED (same rule as attendance — see _completed_sql). Pass every identity
    that is the same person (a member plus the guest names merged into them).

    Computed, not counted. The old counters were bumped at /erc and only reset
    by an OUT/MAYBE vote, so a member who simply skipped three games kept their
    streak; a cancelled game extended it; and merged aliases kept separate
    counts. History can't drift from what actually happened.

    Games are ordered by when they ended (id breaks ties — a batch closed
    together on one boot shares a timestamp).
    """
    user_ids = [u for u in user_ids if isinstance(u, int)]
    proxy_names = [n for n in proxy_names if n]
    empty = {'current_streak': 0, 'best_streak': 0}
    if not user_ids and not proxy_names:
        return empty
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"SELECT r.id FROM rollcalls r WHERE r.chat_id = {ph} AND {_completed_sql('r')} "
                f"ORDER BY r.ended_at, r.id",
                (chat_id,),
            )
            games = [(row[0] if not isinstance(row, dict) else row['id']) for row in cursor.fetchall()]
            played: set = set()
            if user_ids:
                cursor.execute(
                    f"SELECT r.id FROM users u JOIN rollcalls r ON r.id = u.rollcall_id "
                    f"WHERE r.chat_id = {ph} AND {_completed_sql('r')} AND {_user_played_sql('u', 'r')} "
                    f"AND u.user_id IN ({','.join([ph] * len(user_ids))})",
                    (chat_id, *user_ids),
                )
                played.update((row[0] if not isinstance(row, dict) else row['id']) for row in cursor.fetchall())
            if proxy_names:
                cursor.execute(
                    f"SELECT r.id FROM proxy_users p JOIN rollcalls r ON r.id = p.rollcall_id "
                    f"WHERE r.chat_id = {ph} AND {_completed_sql('r')} AND {_proxy_played_sql('p', 'r')} "
                    f"AND LOWER(p.name) IN ({','.join(['LOWER(' + ph + ')'] * len(proxy_names))})",
                    (chat_id, *proxy_names),
                )
                played.update((row[0] if not isinstance(row, dict) else row['id']) for row in cursor.fetchall())
        run = best = 0
        for gid in games:
            run = run + 1 if gid in played else 0
            best = max(best, run)
        return {'current_streak': run, 'best_streak': best}
    except Exception:
        logging.exception("get_streaks_for failed chat=%s", chat_id)
        return empty


def get_user_streaks(chat_id: int, user_id: int) -> Dict:
    """Streaks for a real user, including games played under guest names
    merged into them (they are this member's games)."""
    return get_streaks_for(chat_id, [user_id], _merged_alias_names(chat_id, user_id))


def get_proxy_streaks(chat_id: int, proxy_name: str) -> Dict:
    """Streaks for a guest/proxy name on its own. A name merged into someone
    is part of THEIR streak — use services.identity for the folded view."""
    return get_streaks_for(chat_id, [], [proxy_name])


# ── What counts as a game played ──────────────────────────────────────────────
# ONE definition, used by every attendance number the bot shows (/stats,
# leaderboard, milestones, streaks, portal, wrap-up). These used to disagree:
# some excluded cancelled games and some didn't, none excluded no-shows, and
# milestones ignored merged aliases — so "game #10" was announced at a
# member's real 9th game, or after a game they never turned up to.
#
#   a COMPLETED game  = ended, and not cancelled (/xrc games never happened)
#   a member PLAYED it = final status IN, and not marked a no-show (ghost)
#
# ghost_events is the per-game no-show record; it is only ever written by
# services.ghost.apply_marking and never deleted (forgiving / /clear_absent
# reset the penalty COUNT, they don't say the person turned up).

def _completed_sql(r: str = "r") -> str:
    f = 'FALSE' if db_type == 'postgresql' else '0'
    return f"{r}.is_active = {f} AND COALESCE({r}.is_cancelled, {f}) = {f}"


def _user_played_sql(u: str = "u", r: str = "r") -> str:
    return (f"{u}.status = 'in' AND NOT EXISTS (SELECT 1 FROM ghost_events ge "
            f"WHERE ge.rollcall_id = {r}.id AND ge.user_id = {u}.user_id)")


def _user_voted_sql(uid: str, chat: str) -> str:
    """Games this person VOTED in: completed games where they have a row at
    all (IN, OUT, MAYBE or waiting) — read from game history like Played, so
    Voted in can never be lower than Played. The old user_stats.total_rollcalls
    counter only started counting on 2026-06-03 (it was never incremented
    before), so a long-standing member showed e.g. "Played 53, Voted in 43"."""
    return (f"(SELECT COUNT(DISTINCT uv.rollcall_id) FROM users uv "
            f"JOIN rollcalls rv ON uv.rollcall_id = rv.id "
            f"WHERE rv.chat_id = {chat} AND uv.user_id = {uid} AND {_completed_sql('rv')})")


_ZERO_GAMES = {'total_rollcalls': 0, 'attended': 0, 'total_in': 0, 'total_out': 0,
               'total_maybe': 0, 'total_waitlist': 0}


def _games_row(row) -> Dict:
    if row is None:
        return dict(_ZERO_GAMES)
    vals = list(row.values()) if isinstance(row, dict) else list(row)
    keys = ('total_rollcalls', 'attended', 'total_in', 'total_out', 'total_maybe', 'total_waitlist')
    return {k: int(v or 0) for k, v in zip(keys, vals)}


def get_user_game_breakdown(chat_id: int, user_id: int) -> Dict:
    """One member's record in this chat, from game history — the same rule
    as a guest's (get_proxy_stats), so the two fold together cleanly:
    total_rollcalls = completed games they voted in, attended = played
    (_user_played_sql), total_in/out/maybe/waitlist = their FINAL answer in
    each of those games. The four answers add up to total_rollcalls, and
    attended can never exceed it. Does not fold aliases (services.identity
    does). Replaces the user_stats counters, which only began counting in
    2026 (votes in January, games voted in on 2026-06-03) and counted taps,
    not games."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(f"""
                SELECT COUNT(*),
                       SUM(CASE WHEN {_user_played_sql('u', 'r')} THEN 1 ELSE 0 END),
                       SUM(CASE WHEN u.status = 'in'       THEN 1 ELSE 0 END),
                       SUM(CASE WHEN u.status = 'out'      THEN 1 ELSE 0 END),
                       SUM(CASE WHEN u.status = 'maybe'    THEN 1 ELSE 0 END),
                       SUM(CASE WHEN u.status = 'waitlist' THEN 1 ELSE 0 END)
                FROM users u
                JOIN rollcalls r ON u.rollcall_id = r.id
                WHERE r.chat_id = {ph} AND u.user_id = {ph} AND {_completed_sql('r')}
            """, (chat_id, user_id))
            return _games_row(cursor.fetchone())
    except Exception:
        logging.exception("get_user_game_breakdown failed")
        return dict(_ZERO_GAMES)


# When one person had two of their names on the same game (a member and a
# guest name later merged into them, or two merged guest names), the answer
# that game counts as: the strongest of the rows.
_ANSWER_RANK = {'in': 4, 'waitlist': 3, 'maybe': 2, 'out': 1}


def get_person_game_breakdown(chat_id: int, user_ids=(), proxy_names=()) -> Dict:
    """One PERSON's record across all their identities (member ids and guest
    names merged into them), each completed game counted ONCE — the same
    shape as get_user_game_breakdown. Summing each identity's own record
    counted a game twice when two of the person's names were on it (e.g.
    an admin added "Ravi" as a guest and Ravi also voted, later merged):
    Played 2 for one game. Per game: played if any of the rows played;
    the answer is the strongest row (IN > WAITLIST > MAYBE > OUT)."""
    user_ids = [u for u in user_ids if isinstance(u, int)]
    proxy_names = [n for n in proxy_names if n]
    if not user_ids and not proxy_names:
        return dict(_ZERO_GAMES)
    try:
        with _cursor() as cursor:
            p = ph()
            parts, params = [], []
            if user_ids:
                parts.append(
                    f"SELECT r.id, u.status, CASE WHEN {_user_played_sql('u', 'r')} THEN 1 ELSE 0 END "
                    f"FROM users u JOIN rollcalls r ON u.rollcall_id = r.id "
                    f"WHERE r.chat_id = {p} AND {_completed_sql('r')} "
                    f"AND u.user_id IN ({','.join([p] * len(user_ids))})")
                params += [chat_id, *user_ids]
            if proxy_names:
                parts.append(
                    f"SELECT r.id, pu.status, CASE WHEN {_proxy_played_sql('pu', 'r')} THEN 1 ELSE 0 END "
                    f"FROM proxy_users pu JOIN rollcalls r ON pu.rollcall_id = r.id "
                    f"WHERE r.chat_id = {p} AND {_completed_sql('r')} "
                    f"AND LOWER(pu.name) IN ({','.join([f'LOWER({p})'] * len(proxy_names))})")
                params += [chat_id, *proxy_names]
            cursor.execute(" UNION ALL ".join(parts), params)
            games: Dict = {}
            for row in cursor.fetchall():
                gid, status, played = (list(row.values()) if isinstance(row, dict) else list(row))[:3]
                g = games.setdefault(gid, {'played': False, 'answer': None})
                g['played'] = g['played'] or bool(played)
                if _ANSWER_RANK.get(status, 0) > _ANSWER_RANK.get(g['answer'], 0):
                    g['answer'] = status
            out = dict(_ZERO_GAMES)
            out['total_rollcalls'] = len(games)
            out['attended'] = sum(1 for g in games.values() if g['played'])
            for g in games.values():
                key = {'in': 'total_in', 'out': 'total_out', 'maybe': 'total_maybe',
                       'waitlist': 'total_waitlist'}.get(g['answer'])
                if key:
                    out[key] += 1
            return out
    except Exception:
        logging.exception("get_person_game_breakdown failed")
        return dict(_ZERO_GAMES)


def _proxy_played_sql(p: str = "p", r: str = "r") -> str:
    return (f"{p}.status = 'in' AND NOT EXISTS (SELECT 1 FROM ghost_events ge "
            f"WHERE ge.rollcall_id = {r}.id AND ge.user_id IS NULL "
            f"AND LOWER(ge.proxy_name) = LOWER({p}.name))")


# ── Late drops ──────────────────────────────────────────────────────────────
# A member who was IN and moved OUT/MAYBE close to game time (rule and window:
# services.voting). Recorded mechanically at the vote — it is the only moment
# that knows both "was IN" and the time; nothing after can reconstruct it.
# Counted with the same rule as "played": only completed (not cancelled)
# games, and not when the member ended that game IN anyway (dropped, then
# came back). One row per member per game however often they flip.

def _late_drop_counts_sql(ld: str = "ld") -> str:
    return (f"EXISTS (SELECT 1 FROM rollcalls r WHERE r.id = {ld}.rollcall_id AND {_completed_sql('r')}) "
            f"AND NOT EXISTS (SELECT 1 FROM users u WHERE u.rollcall_id = {ld}.rollcall_id "
            f"AND u.user_id = {ld}.user_id AND u.status = 'in')")


def add_late_drop(rollcall_id: int, chat_id: int, user_id: int, user_name: str,
                  minutes_before: int) -> bool:
    """Record a late drop. Returns True only when a new row was written."""
    try:
        with _cursor(commit=True) as cursor:
            if db_type == 'postgresql':
                cursor.execute(
                    """INSERT INTO late_drops (rollcall_id, chat_id, user_id, user_name, minutes_before)
                       VALUES (%s, %s, %s, %s, %s) ON CONFLICT (rollcall_id, user_id) DO NOTHING""",
                    (rollcall_id, chat_id, user_id, user_name, minutes_before))
            else:
                cursor.execute(
                    """INSERT OR IGNORE INTO late_drops (rollcall_id, chat_id, user_id, user_name, minutes_before)
                       VALUES (?, ?, ?, ?, ?)""",
                    (rollcall_id, chat_id, user_id, user_name, minutes_before))
            return cursor.rowcount > 0
    except Exception:
        logging.exception("Error recording late drop rc=%s user=%s", rollcall_id, user_id)
        return False


def get_late_drop_count(chat_id: int, user_id: int) -> int:
    ph = '%s' if db_type == 'postgresql' else '?'
    try:
        with _cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) AS n FROM late_drops ld "
                f"WHERE ld.chat_id = {ph} AND ld.user_id = {ph} AND {_late_drop_counts_sql()}",
                (chat_id, user_id))
            row = cursor.fetchone()
            return int((dict(row) if row else {}).get('n') or 0)
    except Exception:
        logging.exception("Error counting late drops chat=%s user=%s", chat_id, user_id)
        return 0


def get_late_drop_leaderboard(chat_id: int, limit: int = 5) -> List[Dict]:
    """Members with the most late drops, most first: user_id, user_name, late_drops."""
    ph = '%s' if db_type == 'postgresql' else '?'
    try:
        with _cursor() as cursor:
            cursor.execute(
                f"SELECT ld.user_id, COUNT(*) AS late_drops, MAX(ld.dropped_at) AS last_at "
                f"FROM late_drops ld WHERE ld.chat_id = {ph} AND {_late_drop_counts_sql()} "
                f"GROUP BY ld.user_id ORDER BY late_drops DESC, last_at DESC LIMIT {ph}",
                (chat_id, limit))
            rows = [dict(r) for r in cursor.fetchall()]
            for r in rows:
                cursor.execute(
                    f"SELECT user_name FROM late_drops WHERE chat_id = {ph} AND user_id = {ph} "
                    f"ORDER BY dropped_at DESC, id DESC LIMIT 1", (chat_id, r['user_id']))
                n = cursor.fetchone()
                r['user_name'] = (dict(n) if n else {}).get('user_name')
                r['late_drops'] = int(r['late_drops'] or 0)
            return rows
    except Exception:
        logging.exception("Error building late-drop leaderboard chat=%s", chat_id)
        return []


def get_chat_ended_rollcall_count(chat_id: int) -> int:
    """Return the number of COMPLETED games in this chat (ended, not cancelled).

    Used as the denominator for Voting% and Attendance% in /stats — both
    rates measure each user against ALL completed games, not just sessions
    they participated in. That's the only way "voting %" means engagement
    rather than "100% trivially because they voted at least once."
    A cancelled game never happened, so it is in neither side of the ratio.
    """
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"SELECT COUNT(*) FROM rollcalls r WHERE r.chat_id = {ph} AND {_completed_sql('r')}",
                (chat_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return 0
            if isinstance(row, dict):
                return int(next(iter(row.values())) or 0)
            return int(row[0] or 0)
    except Exception as e:
        logging.exception(f"Error counting ended rollcalls: {e}")
        return 0


def get_chat_session_count(chat_id: int) -> int:
    """Completed games in this chat — the portal's name for
    get_chat_ended_rollcall_count. Kept as an alias so both screens are
    guaranteed to use the same count."""
    return get_chat_ended_rollcall_count(chat_id)


def get_user_attendance_count(chat_id: int, user_id: int) -> int:
    """Return the number of games this user PLAYED in this chat (see
    _completed_sql / _user_played_sql). This is the authoritative attendance
    number — user_stats.total_in counts every IN VOTE (which inflates if a
    user flips IN→OUT→IN within one session), so it must not be used for
    attendance %. Does not fold merged aliases; services.identity does.
    """
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(f"""
                SELECT COUNT(*) FROM users u
                JOIN rollcalls r ON u.rollcall_id = r.id
                WHERE r.chat_id = {ph} AND u.user_id = {ph}
                  AND {_completed_sql('r')} AND {_user_played_sql('u', 'r')}
            """, (chat_id, user_id))
            row = cursor.fetchone()
            if row is None:
                return 0
            if isinstance(row, dict):
                return int(next(iter(row.values())) or 0)
            return int(row[0] or 0)
    except Exception as e:
        logging.exception(f"Error counting attendance: {e}")
        return 0


# chat_id → (write_seq, monotonic, rows). One stats page reads the board several
# times (ranks, player counts, the board itself) and nothing in between can
# have changed it: a write anywhere moves write_seq. The age limit covers a
# write made by another process (a restore, a merge script).
_board_cache: Dict[int, tuple] = {}
_BOARD_CACHE_SECONDS = 20


def get_leaderboard_by_attendance(chat_id: int, limit: int = 10) -> List[Dict]:
    """The first `limit` rows of _attendance_board."""
    seq, now = write_seq(), time.monotonic()
    hit = _board_cache.get(chat_id)
    if not hit or hit[0] != seq or now - hit[1] >= _BOARD_CACHE_SECONDS:
        rows = _attendance_board(chat_id)
        if rows is None:
            return []                    # failed (logged): never remembered
        if len(_board_cache) >= 200:
            _board_cache.clear()
        hit = _board_cache[chat_id] = (seq, now, rows)
    return [dict(r) for r in hit[2][:limit]]


def _attendance_board(chat_id: int) -> Optional[List[Dict]]:
    """Return ALL PARTICIPANTS (real users + proxies) ordered by actual
    attendance count (final-IN in ended rollcalls), tiebreak by
    participation count ASC (rewards consistency — fewer sessions to attend
    the same number of times means higher attendance %).

    Each row: kind ('real' or 'proxy'), user_id (int or None), proxy_name
    (str or None), display_name (best-known label), attended,
    total_rollcalls (games voted in), total_in/out/maybe (final answer per
    game — the same for members and proxies, from game history).
    """
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            active_false = 'FALSE' if db_type == 'postgresql' else '0'

            # Real users — from game history, the same rule as proxies below
            # (get_user_game_breakdown). This used to start from user_stats,
            # so a member whose games all predate that counter (2026) was
            # missing from the leaderboard altogether.
            cursor.execute(f"""
                SELECT u.user_id,
                       SUM(CASE WHEN {_user_played_sql('u', 'r')} THEN 1 ELSE 0 END) AS attended,
                       COUNT(*) AS total_rc,
                       SUM(CASE WHEN u.status = 'in'    THEN 1 ELSE 0 END) AS total_in,
                       SUM(CASE WHEN u.status = 'out'   THEN 1 ELSE 0 END) AS total_out,
                       SUM(CASE WHEN u.status = 'maybe' THEN 1 ELSE 0 END) AS total_maybe
                FROM users u
                JOIN rollcalls r ON u.rollcall_id = r.id
                WHERE r.chat_id = {ph} AND {_completed_sql('r')}
                GROUP BY u.user_id
            """, (chat_id,))
            real_rows = cursor.fetchall()

            # Proxies — derived entirely from proxy_users because they have no
            # user_stats counter row. Per-row metrics: attended = COUNT where
            # status='in', total_rc = COUNT (any status), in/out/maybe = COUNT
            # of each. proxy_users is UNIQUE(rollcall_id, name) so each row
            # counts at most once per rollcall.
            cursor.execute(f"""
                SELECT pu.name,
                       SUM(CASE WHEN {_proxy_played_sql('pu', 'r')} THEN 1 ELSE 0 END) AS attended,
                       COUNT(*) AS total_rc,
                       SUM(CASE WHEN pu.status = 'in'    THEN 1 ELSE 0 END) AS total_in,
                       SUM(CASE WHEN pu.status = 'out'   THEN 1 ELSE 0 END) AS total_out,
                       SUM(CASE WHEN pu.status = 'maybe' THEN 1 ELSE 0 END) AS total_maybe
                FROM proxy_users pu
                JOIN rollcalls r ON pu.rollcall_id = r.id
                WHERE r.chat_id = {ph} AND {_completed_sql('r')}
                GROUP BY pu.name
            """, (chat_id,))
            proxy_rows = cursor.fetchall()

            # Real-user display names — latest first_name/username per user_id
            # from ended rollcalls. Filtered by is_active so we don't pull
            # display data from in-progress sessions.
            name_map = {}
            if real_rows:
                uids = [
                    (r['user_id'] if isinstance(r, dict) else r[0])
                    for r in real_rows
                ]
                placeholders = ",".join([ph] * len(uids))
                if db_type == 'postgresql':
                    cursor.execute(f"""
                        SELECT DISTINCT ON (u.user_id) u.user_id, u.first_name, u.username
                        FROM users u
                        JOIN rollcalls r ON u.rollcall_id = r.id
                        WHERE r.chat_id = {ph} AND r.is_active = {active_false}
                          AND u.user_id IN ({placeholders})
                        ORDER BY u.user_id, u.updated_at DESC
                    """, (chat_id, *uids))
                else:
                    cursor.execute(f"""
                        SELECT u.user_id, u.first_name, u.username
                        FROM users u
                        JOIN rollcalls r ON u.rollcall_id = r.id
                        WHERE r.chat_id = {ph} AND r.is_active = {active_false}
                          AND u.user_id IN ({placeholders})
                        ORDER BY u.user_id, u.updated_at ASC
                    """, (chat_id, *uids))
                for ur in cursor.fetchall():
                    if isinstance(ur, dict):
                        name_map[ur['user_id']] = (ur.get('first_name'), ur.get('username'))
                    else:
                        name_map[ur[0]] = (ur[1], ur[2])

            # Materialize unified rows
            unified = []
            for r in real_rows:
                uid = r['user_id'] if isinstance(r, dict) else r[0]
                first_name, username = name_map.get(uid, (None, None))
                unified.append({
                    'kind':            'real',
                    'user_id':         uid,
                    'proxy_name':      None,
                    'display_name':    first_name or username or f"User {uid}",
                    'username':        username,
                    'attended':        int((r['attended']    if isinstance(r, dict) else r[1]) or 0),
                    'total_rollcalls': int((r['total_rc']    if isinstance(r, dict) else r[2]) or 0),
                    'total_in':        int((r['total_in']    if isinstance(r, dict) else r[3]) or 0),
                    'total_out':       int((r['total_out']   if isinstance(r, dict) else r[4]) or 0),
                    'total_maybe':     int((r['total_maybe'] if isinstance(r, dict) else r[5]) or 0),
                })
            for r in proxy_rows:
                name = r['name'] if isinstance(r, dict) else r[0]
                unified.append({
                    'kind':            'proxy',
                    'user_id':         None,
                    'proxy_name':      name,
                    'display_name':    name,
                    'username':        None,
                    'attended':        int((r['attended']    if isinstance(r, dict) else r[1]) or 0),
                    'total_rollcalls': int((r['total_rc']    if isinstance(r, dict) else r[2]) or 0),
                    'total_in':        int((r['total_in']    if isinstance(r, dict) else r[3]) or 0),
                    'total_out':       int((r['total_out']   if isinstance(r, dict) else r[4]) or 0),
                    'total_maybe':     int((r['total_maybe'] if isinstance(r, dict) else r[5]) or 0),
                })

            # Fold merged identity aliases into one combined entry before
            # ranking — a proxy merged into a real user (or into another
            # proxy) must show as a single participant, not two. See
            # services/identity.py.
            from services import identity as identity_svc
            # Batch-fetched once instead of one get_identity_link query per
            # proxy row below — see get_canonical_map.
            canonical_map = identity_svc.get_canonical_map(chat_id)
            collapsed: Dict[tuple, Dict] = {}
            for entry in unified:
                canonical = (identity_svc.resolve_canonical(chat_id, user_id=entry['user_id'])
                             if entry['kind'] == 'real'
                             else canonical_map.get((entry['proxy_name'] or '').lower(),
                                                     {"kind": "proxy", "user_id": None, "proxy_name": entry['proxy_name']}))
                if canonical['kind'] == 'user':
                    key = ('real', canonical['user_id'])
                else:
                    key = ('proxy', (canonical['proxy_name'] or '').lower())

                if key not in collapsed:
                    if canonical['kind'] == 'user':
                        display_name = _member_display_name(chat_id, canonical['user_id'])
                        username = name_map.get(canonical['user_id'], (None, None))[1]
                    else:
                        display_name = canonical['proxy_name']
                        username = None
                    collapsed[key] = {
                        'kind': canonical['kind'] if canonical['kind'] == 'proxy' else 'real',
                        'user_id': canonical['user_id'], 'proxy_name': canonical['proxy_name'],
                        'display_name': display_name, 'username': username,
                        'attended': 0, 'total_rollcalls': 0, 'total_in': 0, 'total_out': 0, 'total_maybe': 0,
                    }
                bucket = collapsed[key]
                bucket.setdefault('_ids', []).append((entry['kind'], entry['user_id'], entry['proxy_name']))
                bucket['attended'] += entry['attended']
                bucket['total_rollcalls'] += entry['total_rollcalls']
                bucket['total_in'] += entry['total_in']
                bucket['total_out'] += entry['total_out']
                bucket['total_maybe'] += entry['total_maybe']
            unified = list(collapsed.values())
            for bucket in unified:
                ids = bucket.pop('_ids', [])
                if len(ids) > 1:
                    # One person under several names: two of them on the same
                    # game is still one game (get_person_game_breakdown).
                    g = get_person_game_breakdown(
                        chat_id, [u for k, u, _n in ids if k == 'real'],
                        [n for k, _u, n in ids if k == 'proxy'])
                    bucket.update(attended=g['attended'], total_rollcalls=g['total_rollcalls'],
                                  total_in=g['total_in'], total_out=g['total_out'],
                                  total_maybe=g['total_maybe'])

            # Sort by attended DESC, total_rollcalls ASC (rewards consistency),
            # then deterministic tiebreak by display_name ASC.
            unified.sort(key=lambda x: (-x['attended'], x['total_rollcalls'], x['display_name'] or ''))
            return unified
    except Exception as e:
        logging.exception(f"Error fetching attendance leaderboard: {e}")
        return None


def get_proxy_attendance_count(chat_id: int, proxy_name: str) -> int:
    """Same idea as get_user_attendance_count, but for proxy users."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(f"""
                SELECT COUNT(*) FROM proxy_users pu
                JOIN rollcalls r ON pu.rollcall_id = r.id
                WHERE r.chat_id = {ph} AND pu.name = {ph}
                  AND {_completed_sql('r')} AND {_proxy_played_sql('pu', 'r')}
            """, (chat_id, proxy_name))
            row = cursor.fetchone()
            if row is None:
                return 0
            if isinstance(row, dict):
                return int(next(iter(row.values())) or 0)
            return int(row[0] or 0)
    except Exception as e:
        logging.exception(f"Error counting proxy attendance: {e}")
        return 0


def get_proxy_stats(chat_id: int, proxy_name: str) -> Dict:
    """Return a single guest name's record: games answered, played, and the
    final answer per game. Names match case-insensitively, as the leaderboard
    and streaks match them — a guest added as "Mohan" one week and "mohan"
    the next is one person (an exact match showed /stats 3/3 beside a
    leaderboard 4/4, prod 2026-12-15) — and each game counts once."""
    return get_person_game_breakdown(chat_id, (), (proxy_name,))


def get_group_attendance_totals(chat_id: int) -> Dict:
    """Aggregate group-level attendance stats including BOTH real users and
    proxies. Returns: total_rollcalls (ended), real_attendance_slots,
    proxy_attendance_slots, real_participants (distinct user_id),
    proxy_participants (distinct proxy name), real_vote_in/out/maybe and
    proxy_in/out/maybe (final answer per game, from history),
    waitlist_promotions (the one counter: history doesn't record them)."""
    conn = get_connection()
    cursor = None
    out = {
        'total_rollcalls': 0,
        'real_attendance_slots': 0, 'proxy_attendance_slots': 0,
        'real_participants': 0,     'proxy_participants': 0,
        'real_vote_in': 0, 'real_vote_out': 0, 'real_vote_maybe': 0,
        'proxy_in': 0,     'proxy_out': 0,     'proxy_maybe': 0,
        'waitlist_promotions': 0,
    }
    try:
        cursor = conn.cursor()
        ph = '%s' if db_type == 'postgresql' else '?'

        cursor.execute(
            f"SELECT COUNT(*) FROM rollcalls r WHERE r.chat_id = {ph} AND {_completed_sql('r')}",
            (chat_id,),
        )
        row = cursor.fetchone()
        out['total_rollcalls'] = int((row[0] if not isinstance(row, dict) else next(iter(row.values()))) or 0)

        cursor.execute(f"""
            SELECT COUNT(*), COUNT(DISTINCT u.user_id)
            FROM users u
            JOIN rollcalls r ON u.rollcall_id = r.id
            WHERE r.chat_id = {ph} AND {_completed_sql('r')} AND {_user_played_sql('u', 'r')}
        """, (chat_id,))
        row = cursor.fetchone()
        if row is not None:
            if isinstance(row, dict):
                vals = list(row.values())
                out['real_attendance_slots'] = int(vals[0] or 0)
                out['real_participants']     = int(vals[1] or 0)
            else:
                out['real_attendance_slots'] = int(row[0] or 0)
                out['real_participants']     = int(row[1] or 0)

        cursor.execute(f"""
            SELECT COUNT(*), COUNT(DISTINCT LOWER(pu.name))
            FROM proxy_users pu
            JOIN rollcalls r ON pu.rollcall_id = r.id
            WHERE r.chat_id = {ph} AND {_completed_sql('r')} AND {_proxy_played_sql('pu', 'r')}
        """, (chat_id,))
        row = cursor.fetchone()
        if row is not None:
            if isinstance(row, dict):
                vals = list(row.values())
                out['proxy_attendance_slots'] = int(vals[0] or 0)
                out['proxy_participants']     = int(vals[1] or 0)
            else:
                out['proxy_attendance_slots'] = int(row[0] or 0)
                out['proxy_participants']     = int(row[1] or 0)

        # Members' final answer per game, from history — the same rule as the
        # proxy line below. This summed the user_stats tap counters (only
        # kept since 2026), so the two lines counted different things.
        cursor.execute(f"""
            SELECT SUM(CASE WHEN u.status = 'in'    THEN 1 ELSE 0 END),
                   SUM(CASE WHEN u.status = 'out'   THEN 1 ELSE 0 END),
                   SUM(CASE WHEN u.status = 'maybe' THEN 1 ELSE 0 END)
            FROM users u
            JOIN rollcalls r ON u.rollcall_id = r.id
            WHERE r.chat_id = {ph} AND {_completed_sql('r')}
        """, (chat_id,))
        row = cursor.fetchone()
        if row is not None:
            vals = list(row.values()) if isinstance(row, dict) else list(row)
            out['real_vote_in'], out['real_vote_out'], out['real_vote_maybe'] = (
                int(v or 0) for v in vals[:3])
        cursor.execute(f"SELECT SUM(total_waiting_to_in) FROM user_stats WHERE chat_id = {ph}",
                       (chat_id,))
        row = cursor.fetchone()
        if row is not None:
            out['waitlist_promotions'] = int((next(iter(row.values())) if isinstance(row, dict)
                                              else row[0]) or 0)

        cursor.execute(f"""
            SELECT SUM(CASE WHEN pu.status = 'in'    THEN 1 ELSE 0 END),
                   SUM(CASE WHEN pu.status = 'out'   THEN 1 ELSE 0 END),
                   SUM(CASE WHEN pu.status = 'maybe' THEN 1 ELSE 0 END)
            FROM proxy_users pu
            JOIN rollcalls r ON pu.rollcall_id = r.id
            WHERE r.chat_id = {ph} AND {_completed_sql('r')}
        """, (chat_id,))
        row = cursor.fetchone()
        if row is not None:
            if isinstance(row, dict):
                vals = list(row.values())
                out['proxy_in']    = int(vals[0] or 0)
                out['proxy_out']   = int(vals[1] or 0)
                out['proxy_maybe'] = int(vals[2] or 0)
            else:
                out['proxy_in']    = int(row[0] or 0)
                out['proxy_out']   = int(row[1] or 0)
                out['proxy_maybe'] = int(row[2] or 0)

        return out
    except Exception as e:
        logging.exception(f"Error fetching group attendance totals: {e}")
        return out
    finally:
        if cursor is not None:
            cursor.close()
        if db_type == 'postgresql':
            release_connection(conn)


def get_bot_attendance_totals() -> Dict:
    """Bot-wide aggregate of real-attendance slots + active group counts.
    Companion to build_bot_stats_text — does NOT scope to a single chat."""
    conn = get_connection()
    cursor = None
    out = {'real_attendance_slots': 0, 'proxy_attendance_slots': 0,
           'ended_rollcalls': 0, 'real_participants': 0, 'proxy_participants': 0}
    try:
        cursor = conn.cursor()

        cursor.execute(f"SELECT COUNT(*) FROM rollcalls r WHERE {_completed_sql('r')}")
        row = cursor.fetchone()
        out['ended_rollcalls'] = int((row[0] if not isinstance(row, dict) else next(iter(row.values()))) or 0)

        cursor.execute(f"""
            SELECT COUNT(*), COUNT(DISTINCT u.user_id)
            FROM users u JOIN rollcalls r ON u.rollcall_id = r.id
            WHERE {_completed_sql('r')} AND {_user_played_sql('u', 'r')}
        """)
        row = cursor.fetchone()
        if row is not None:
            if isinstance(row, dict):
                vals = list(row.values())
                out['real_attendance_slots'] = int(vals[0] or 0)
                out['real_participants']     = int(vals[1] or 0)
            else:
                out['real_attendance_slots'] = int(row[0] or 0)
                out['real_participants']     = int(row[1] or 0)

        cursor.execute(f"""
            SELECT COUNT(*), COUNT(DISTINCT LOWER(pu.name))
            FROM proxy_users pu JOIN rollcalls r ON pu.rollcall_id = r.id
            WHERE {_completed_sql('r')} AND {_proxy_played_sql('pu', 'r')}
        """)
        row = cursor.fetchone()
        if row is not None:
            if isinstance(row, dict):
                vals = list(row.values())
                out['proxy_attendance_slots'] = int(vals[0] or 0)
                out['proxy_participants']     = int(vals[1] or 0)
            else:
                out['proxy_attendance_slots'] = int(row[0] or 0)
                out['proxy_participants']     = int(row[1] or 0)

        return out
    except Exception as e:
        logging.exception(f"Error fetching bot attendance totals: {e}")
        return out
    finally:
        if cursor is not None:
            cursor.close()
        if db_type == 'postgresql':
            release_connection(conn)


def find_proxy_in_chat(chat_id: int, name: str) -> bool:
    """Return True if a proxy named `name` exists in any rollcall of this chat,
    under this name or one linked to it: a guest renamed after their games is
    on the leaderboard as the new name, which no game row carries yet.
    Used by resolve_user_for_stats to fall through to proxy lookup."""
    try:
        from services import identity as identity_svc
        group = identity_svc.get_alias_group(chat_id, proxy_name=name)
        names = [n for n in {name, group["proxy_name"], *group["aliases"]} if n]
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(f"""
                SELECT 1 FROM proxy_users pu
                JOIN rollcalls r ON pu.rollcall_id = r.id
                WHERE r.chat_id = {ph} AND LOWER(pu.name) IN ({','.join([f'LOWER({ph})'] * len(names))})
                LIMIT 1
            """, (chat_id, *names))
            return cursor.fetchone() is not None
    except Exception as e:
        logging.exception(f"Error finding proxy in chat: {e}")
        return False


def find_user_by_username_for_stats(chat_id: int, username: str) -> Optional[Dict]:
    """Look up a real user by @username in this chat's ENDED rollcalls (for
    /stats <@user> resolution). Restricting to ended rollcalls keeps
    in-progress sessions from shadowing real history."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            active_false = 'FALSE' if db_type == 'postgresql' else '0'
            cursor.execute(f"""
                SELECT DISTINCT u.user_id, u.first_name FROM users u
                JOIN rollcalls r ON u.rollcall_id = r.id
                WHERE r.chat_id = {ph} AND u.username = {ph}
                  AND r.is_active = {active_false}
                ORDER BY u.user_id LIMIT 1
            """, (chat_id, username))
            row = cursor.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logging.exception(f"Error finding user by username for stats: {e}")
        return None


def find_users_by_name_for_stats(chat_id: int, name: str) -> List[Dict]:
    """Look up real users by display name in this chat's ENDED rollcalls
    (for /stats <name> resolution). May return multiple rows if several
    users share the name — caller decides how to handle ambiguity."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            active_false = 'FALSE' if db_type == 'postgresql' else '0'
            cursor.execute(f"""
                SELECT u.user_id, MAX(u.first_name) AS first_name,
                       MAX(u.updated_at) AS latest_seen
                FROM users u
                JOIN rollcalls r ON u.rollcall_id = r.id
                WHERE r.chat_id = {ph} AND u.first_name = {ph}
                  AND r.is_active = {active_false}
                GROUP BY u.user_id
                ORDER BY latest_seen DESC
            """, (chat_id, name))
            return [dict(r) for r in cursor.fetchall()]
    except Exception as e:
        logging.exception(f"Error finding users by name for stats: {e}")
        return []


def get_waitlist_promotions(chat_id: int, user_id: int) -> int:
    """How often this member was moved from the waitlist to IN — the ONE
    user_stats counter still shown, because game history doesn't record a
    promotion. Every other number comes from history (get_user_game_breakdown,
    get_streaks_for): the counters only began in 2026 and showed "Played 53,
    Voted in 43" for older members. tests/test_no_counter_reads.py keeps it so."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"SELECT total_waiting_to_in FROM user_stats WHERE chat_id = {ph} AND user_id = {ph}",
                (chat_id, user_id))
            row = cursor.fetchone()
            if not row:
                return 0
            return int((row["total_waiting_to_in"] if isinstance(row, dict) or hasattr(row, "keys")
                        else row[0]) or 0)
    except Exception:
        logging.exception("get_waitlist_promotions failed")
        return 0


def get_rollcall_history(chat_id: int, limit: int = 10, offset: int = 0) -> List[Dict]:
    """Return ended rollcalls for a chat with participant counts, supporting pagination."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            if db_type == 'postgresql':
                cursor.execute(f"""
                    SELECT r.id, r.title, r.ended_at, r.finalize_date, r.created_at, r.is_cancelled,
                        (SELECT COUNT(*) FROM users u WHERE u.rollcall_id = r.id AND u.status = 'in') +
                        (SELECT COUNT(*) FROM proxy_users p WHERE p.rollcall_id = r.id AND p.status = 'in') AS in_count,
                        (SELECT COUNT(*) FROM users u WHERE u.rollcall_id = r.id AND u.status = 'out') +
                        (SELECT COUNT(*) FROM proxy_users p WHERE p.rollcall_id = r.id AND p.status = 'out') AS out_count,
                        (SELECT COUNT(*) FROM users u WHERE u.rollcall_id = r.id AND u.status = 'maybe') +
                        (SELECT COUNT(*) FROM proxy_users p WHERE p.rollcall_id = r.id AND p.status = 'maybe') AS maybe_count,
                        (SELECT COUNT(*) FROM ghost_events g WHERE g.rollcall_id = r.id) AS ghost_count
                    FROM rollcalls r
                    WHERE r.chat_id = {ph} AND r.is_active = FALSE
                    ORDER BY r.ended_at DESC
                    LIMIT {ph} OFFSET {ph}
                """, (chat_id, limit, offset))
            else:
                cursor.execute(f"""
                    SELECT r.id, r.title, r.ended_at, r.finalize_date, r.created_at, r.is_cancelled,
                        (SELECT COUNT(*) FROM users u WHERE u.rollcall_id = r.id AND u.status = 'in') +
                        (SELECT COUNT(*) FROM proxy_users p WHERE p.rollcall_id = r.id AND p.status = 'in') AS in_count,
                        (SELECT COUNT(*) FROM users u WHERE u.rollcall_id = r.id AND u.status = 'out') +
                        (SELECT COUNT(*) FROM proxy_users p WHERE p.rollcall_id = r.id AND p.status = 'out') AS out_count,
                        (SELECT COUNT(*) FROM users u WHERE u.rollcall_id = r.id AND u.status = 'maybe') +
                        (SELECT COUNT(*) FROM proxy_users p WHERE p.rollcall_id = r.id AND p.status = 'maybe') AS maybe_count,
                        (SELECT COUNT(*) FROM ghost_events g WHERE g.rollcall_id = r.id) AS ghost_count
                    FROM rollcalls r
                    WHERE r.chat_id = {ph} AND r.is_active = 0
                    ORDER BY r.ended_at DESC
                    LIMIT {ph} OFFSET {ph}
                """, (chat_id, limit, offset))
            return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logging.exception(f"Error getting rollcall history: {e}")
        return []


def _merged_alias_names(chat_id: int, user_id: int) -> List[str]:
    """Guest/proxy names currently merged INTO this member in this chat.

    Their games are this member's games — that is what merging means — but
    they live in `proxy_users` under a name, not in `users` under a user_id,
    so any query that only reads `users` silently drops them.
    """
    try:
        return [l["alias_proxy_name"] for l in
                get_links_by_canonical(chat_id, canonical_user_id=user_id)
                if l.get("alias_proxy_name")]
    except Exception:
        logging.exception("_merged_alias_names failed")
        return []


def get_user_session_history(chat_id: int, user_id: int, limit: int = 15) -> List[Dict]:
    """The latest ended rollcalls, one row per GAME, with the member's status
    in each ('miss' = did not vote, 'ghost' = IN but marked a no-show,
    'cancelled').

    Games played under a guest name merged into them are theirs. When several
    of their names were on one game it is read as get_person_game_breakdown
    reads it — played if any of them played, else the strongest answer — so
    this list and the "games played" number beside it always agree.
    """
    try:
        aliases = _merged_alias_names(chat_id, user_id)
        with _cursor() as cursor:
            p = ph()
            false = 'FALSE' if db_type == 'postgresql' else '0'
            cursor.execute(f"""
                SELECT r.id, r.title, r.ended_at, r.finalize_date, r.created_at, r.is_cancelled
                FROM rollcalls r
                WHERE r.chat_id = {p} AND r.is_active = {false}
                ORDER BY r.ended_at DESC, r.id DESC
                LIMIT {p}
            """, (chat_id, limit))
            games = [dict(row) for row in cursor.fetchall()]
            if not games:
                return []
            ids = [g['id'] for g in games]
            marks = ','.join([p] * len(ids))
            sql = (f"SELECT r.id, u.status, CASE WHEN {_user_played_sql('u', 'r')} THEN 1 ELSE 0 END "
                   f"FROM users u JOIN rollcalls r ON r.id = u.rollcall_id "
                   f"WHERE u.user_id = {p} AND r.id IN ({marks})")
            params = [user_id, *ids]
            if aliases:
                sql += (f" UNION ALL SELECT r.id, pu.status, CASE WHEN {_proxy_played_sql('pu', 'r')} THEN 1 ELSE 0 END "
                        f"FROM proxy_users pu JOIN rollcalls r ON r.id = pu.rollcall_id "
                        f"WHERE LOWER(pu.name) IN ({','.join([f'LOWER({p})'] * len(aliases))}) AND r.id IN ({marks})")
                params += [*aliases, *ids]
            cursor.execute(sql, params)
            answers: Dict = {}
            for gid, status, played in (tuple(row) for row in cursor.fetchall()):
                if status == 'in' and not played:
                    status, rank = 'ghost', 4
                else:
                    rank = 5 if status == 'in' else _ANSWER_RANK.get(status, 0)
                if rank > answers.get(gid, (None, 0))[1]:
                    answers[gid] = (status, rank)
        for g in games:
            g['status'] = 'cancelled' if g.pop('is_cancelled') else answers.get(g['id'], ('miss',))[0]
        return games
    except Exception as e:
        logging.exception("Error getting user session history: %s", e)
        return []


def get_user_voted_chats(tg_user_id: int) -> List[Dict]:
    """Return all chats where tg_user_id has voting history.

    Each entry: chat_id, group_name, timezone, group_web_token,
    sessions_attended, total_sessions, total_voted, current_streak,
    best_streak, ghost_count.
    """
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            active_false = 'FALSE' if db_type == 'postgresql' else '0'
            cancel_false = 'FALSE' if db_type == 'postgresql' else '0'
            cursor.execute(f"""
                SELECT
                    us.chat_id,
                    c.group_name,
                    COALESCE(c.timezone, 'Asia/Kolkata') AS timezone,
                    c.group_web_token,
                    {_user_voted_sql('us.user_id', 'us.chat_id')} AS total_voted,
                    (SELECT COUNT(*) FROM users u2
                     JOIN rollcalls r2 ON u2.rollcall_id = r2.id
                     WHERE r2.chat_id = us.chat_id AND u2.user_id = us.user_id
                       AND {_completed_sql('r2')} AND {_user_played_sql('u2', 'r2')}
                    ) AS sessions_attended,
                    (SELECT COUNT(*) FROM rollcalls r3
                     WHERE r3.chat_id = us.chat_id AND r3.is_active = {active_false}
                     AND COALESCE(r3.is_cancelled, {cancel_false}) = {cancel_false}
                    ) AS total_sessions,
                    COALESCE((SELECT gr.ghost_count FROM ghost_records gr
                     WHERE gr.chat_id = us.chat_id AND gr.user_id = us.user_id
                       AND gr.proxy_name IS NULL LIMIT 1), 0) AS ghost_count
                FROM (
                    -- every chat they have a game row in, open games included
                    -- (never the user_stats counters: they began mid-2026),
                    -- plus chats where a guest name merged into them played
                    -- (their games may all be under that name)
                    SELECT r0.chat_id, u0.user_id FROM users u0
                    JOIN rollcalls r0 ON r0.id = u0.rollcall_id WHERE u0.user_id = {ph}
                    UNION
                    SELECT il.chat_id, il.canonical_user_id FROM identity_links il
                    WHERE il.canonical_user_id = {ph} AND il.status = 'linked'
                ) us
                JOIN chats c ON c.chat_id = us.chat_id
                ORDER BY sessions_attended DESC
            """, (tg_user_id, tg_user_id))
            rows = [dict(row) for row in cursor.fetchall()]

        # Games played under a guest name later merged into this member are
        # theirs. The subquery above counts `users` rows only, so without this
        # the portal shows a member fewer games than the group's own
        # leaderboard credits them with — for the same person, on two screens.
        # Done per-chat in Python rather than in SQL because the alias set is
        # per-chat and the query above spans every chat at once.
        for row in rows:
            aliases = _merged_alias_names(row["chat_id"], tg_user_id)
            # Streaks from history, not the old user_stats counters — same
            # numbers /stats shows (see get_streaks_for).
            row.update(get_streaks_for(row["chat_id"], [tg_user_id], aliases))
            if not aliases:
                continue
            from services.identity import combined_ghost_count
            row["ghost_count"] = combined_ghost_count(row["chat_id"], user_id=tg_user_id)
            # Each game once, even when their own vote and a merged guest
            # name were both on it (get_person_game_breakdown).
            g = get_person_game_breakdown(row["chat_id"], [tg_user_id], aliases)
            row["sessions_attended"] = g["attended"]
            row["total_voted"] = g["total_rollcalls"]
        rows.sort(key=lambda r: -int(r.get("sessions_attended") or 0))
        return rows
    except Exception as e:
        logging.exception("Error in get_user_voted_chats: %s", e)
        return []


def get_member_chats(user_id: int) -> List[Dict]:
    """Return chats where user_id is a currently-active tracked member —
    broader than get_user_voted_chats: chat_members is populated by the
    member-tracking middleware on ANY message or button tap in a group
    (see bot_state.py), not just completed votes. Catches someone who's
    active in a group's chat but hasn't (yet) cast a vote there.

    Only chat_id/group_name/timezone/group_web_token — no per-user stats,
    since none exist without a user_stats row (that's the whole point of
    this being a separate, cheaper query rather than an outer join baked
    into get_user_voted_chats).
    """
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            active_val = True if db_type == 'postgresql' else 1
            cursor.execute(f"""
                SELECT DISTINCT cm.chat_id, c.group_name,
                       COALESCE(c.timezone, 'Asia/Kolkata') AS timezone,
                       c.group_web_token
                FROM chat_members cm
                JOIN chats c ON c.chat_id = cm.chat_id
                WHERE cm.user_id = {ph} AND cm.is_active = {ph}
            """, (user_id, active_val))
            return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logging.exception("Error in get_member_chats: %s", e)
        return []


def get_user_rank_in_chat(chat_id: int, user_id: int) -> Optional[int]:
    """Return 1-based leaderboard rank for user in this chat (by final-IN count).

    Ranked off the SAME numbers get_leaderboard_by_attendance shows, which
    means folding merged aliases in. This used to be its own SQL counting
    users rows by user_id and ignoring proxy_users entirely, so a member
    whose guest-era games had been merged into them was ranked on fewer
    games than the leaderboard credited them with — the portal showed
    "#4 of 20" next to a leaderboard putting them second.
    """
    try:
        board = get_leaderboard_by_attendance(chat_id, limit=10_000)
        for i, row in enumerate(board):
            if row.get("kind") == "real" and row.get("user_id") == user_id:
                # Ranked among players only, like services.stats.leaderboard;
                # the board is sorted by games played, so i+1 is that rank.
                return i + 1 if int(row.get("attended") or 0) > 0 else None
        return None
    except Exception as e:
        logging.exception(f"Error computing user rank: {e}")
        return None

def get_user_upcoming_scheduled_rollcalls(tg_user_id: int, limit: int = 10) -> List[Dict]:
    """Upcoming (unfired) scheduled rollcalls in every group the user plays in or belongs to."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            if db_type == 'postgresql':
                cursor.execute(f"""
                    SELECT sr.id, sr.chat_id, sr.title, sr.scheduled_at,
                           c.group_name, c.group_web_token
                    FROM scheduled_rollcalls sr
                    JOIN chats c ON c.chat_id = sr.chat_id
                    WHERE sr.is_fired = FALSE
                      AND sr.chat_id IN (
                          -- a group they have played or voted in (game rows,
                          -- not the user_stats counters, which began mid-2026
                          -- and left long-time members out) or belong to now
                          SELECT r0.chat_id FROM users u0
                          JOIN rollcalls r0 ON r0.id = u0.rollcall_id
                          WHERE u0.user_id = {ph}
                          UNION
                          SELECT chat_id FROM chat_members
                          WHERE user_id = {ph} AND is_active = TRUE
                      )
                      -- ...but not one they left or were removed from: game
                      -- rows outlive membership (an old member with no
                      -- chat_members row at all still counts)
                      AND sr.chat_id NOT IN (
                          SELECT chat_id FROM chat_members
                          WHERE user_id = {ph} AND is_active = FALSE
                      )
                    ORDER BY sr.scheduled_at ASC
                    LIMIT {ph}
                """, (tg_user_id, tg_user_id, tg_user_id, limit))
            else:
                cursor.execute(f"""
                    SELECT sr.id, sr.chat_id, sr.title, sr.scheduled_at,
                           c.group_name, c.group_web_token
                    FROM scheduled_rollcalls sr
                    JOIN chats c ON c.chat_id = sr.chat_id
                    WHERE sr.is_fired = 0
                      AND sr.chat_id IN (
                          -- a group they have played or voted in (game rows,
                          -- not the user_stats counters, which began mid-2026
                          -- and left long-time members out) or belong to now
                          SELECT r0.chat_id FROM users u0
                          JOIN rollcalls r0 ON r0.id = u0.rollcall_id
                          WHERE u0.user_id = {ph}
                          UNION
                          SELECT chat_id FROM chat_members
                          WHERE user_id = {ph} AND is_active = 1
                      )
                      -- ...but not one they left or were removed from: game
                      -- rows outlive membership (an old member with no
                      -- chat_members row at all still counts)
                      AND sr.chat_id NOT IN (
                          SELECT chat_id FROM chat_members
                          WHERE user_id = {ph} AND is_active = 0
                      )
                    ORDER BY sr.scheduled_at ASC
                    LIMIT {ph}
                """, (tg_user_id, tg_user_id, tg_user_id, limit))
            return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logging.exception("Error in get_user_upcoming_scheduled_rollcalls: %s", e)
        return []


def log_admin_action(
    chat_id: int,
    admin_id: int,
    admin_name: str,
    action_type: str,
    target_name: str = None,
    rollcall_id: int = None,
    details: str = None,
) -> None:
    """Record an admin action in the audit log. Best effort: a failure here
    is logged and never costs the action itself."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"INSERT INTO admin_actions (chat_id, admin_id, admin_name, action_type, target_name, rollcall_id, details) "
                f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})",
                (chat_id, admin_id, admin_name, action_type, target_name, rollcall_id, details),
            )
    except Exception as e:
        logging.exception(f"Error logging admin action: {e}")


def get_admin_audit_log(chat_id: int, limit: int = 15, offset: int = 0) -> List[Dict]:
    """Return admin/command actions for a chat with pagination support."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"SELECT id, admin_name, action_type, target_name, rollcall_id, details, created_at "
                f"FROM admin_actions WHERE chat_id = {ph} AND action_type NOT IN ('vote', 'teams') "
                f"ORDER BY created_at DESC LIMIT {ph} OFFSET {ph}",
                (chat_id, limit, offset),
            )
            return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logging.exception(f"Error fetching admin audit log: {e}")
        return []


def count_admin_audit_log(chat_id: int) -> int:
    """Return total number of recorded actions for a chat."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"SELECT COUNT(*) FROM admin_actions WHERE chat_id = {ph} AND action_type NOT IN ('vote', 'teams')",
                (chat_id,),
            )
            row = cursor.fetchone()
            return row[0] if row else 0
    except Exception as e:
        logging.exception(f"Error counting admin audit log: {e}")
        return 0


# How fresh chat_members.last_seen is kept for someone who keeps writing.
_MEMBER_SEEN_EVERY = timedelta(minutes=10)


def upsert_chat_member(chat_id: int, user_id: int, first_name: str, username: str = None) -> str:
    """Insert or update a chat member record. Returns the name this group
    shows for them: first_name, or the name an admin gave them, which their
    account's own name never overwrites (services/rename).

    Called every time a real Telegram user votes so that display names stay
    fresh and the member is (re-)marked active.
    """
    try:
        ph = '%s' if db_type == 'postgresql' else '?'
        now = _utcnow_naive()
        # Runs on every message and tap in every group: when nothing about
        # them changed and they were seen minutes ago, reading is enough (a
        # write is a disk flush, and it resets every group's cached state).
        with _cursor() as cursor:
            cursor.execute(
                f"SELECT first_name, username, is_active, last_seen, custom_name, tg_name FROM chat_members "
                f"WHERE chat_id = {ph} AND user_id = {ph}", (chat_id, user_id))
            row = cursor.fetchone()
        custom = row[4] if row else None
        own = first_name
        if custom:
            # Callers that looked the member up here pass the custom name back.
            own = row[5] if first_name == custom else first_name
            first_name = custom
        if row and bool(row[2]) and (row[0], row[1]) == (first_name, username) and (not custom or row[5] == own):
            seen = row[3]
            if isinstance(seen, str):
                try:
                    seen = datetime.fromisoformat(seen)
                except ValueError:
                    seen = None
            if seen is not None and timedelta(0) <= now - seen < _MEMBER_SEEN_EVERY:
                return first_name
        with _cursor(commit=True) as cursor:
            if db_type == 'postgresql':
                cursor.execute(f"""
                    INSERT INTO chat_members (chat_id, user_id, first_name, username, is_active, last_seen)
                    VALUES ({ph}, {ph}, {ph}, {ph}, TRUE, {ph})
                    ON CONFLICT (chat_id, user_id) DO UPDATE SET
                        first_name = EXCLUDED.first_name,
                        username   = EXCLUDED.username,
                        is_active  = TRUE,
                        last_seen  = EXCLUDED.last_seen
                """, (chat_id, user_id, first_name, username, now))
            else:
                cursor.execute(f"""
                    INSERT INTO chat_members (chat_id, user_id, first_name, username, is_active, last_seen)
                    VALUES ({ph}, {ph}, {ph}, {ph}, 1, {ph})
                    ON CONFLICT (chat_id, user_id) DO UPDATE SET
                        first_name = excluded.first_name,
                        username   = excluded.username,
                        is_active  = 1,
                        last_seen  = excluded.last_seen
                """, (chat_id, user_id, first_name, username, now))
            if custom and own != row[5]:
                cursor.execute(f"UPDATE chat_members SET tg_name = {ph} WHERE chat_id = {ph} AND user_id = {ph}",
                               (own, chat_id, user_id))
    except Exception as e:
        logging.exception(f"Error upserting chat member: {e}")
    return first_name


def get_member_names(chat_id: int, user_id: int) -> Optional[Dict]:
    """{first_name (shown), custom_name, tg_name} or None if not known here."""
    with _cursor() as cursor:
        cursor.execute(f"SELECT first_name, custom_name, tg_name FROM chat_members "
                       f"WHERE chat_id = {ph()} AND user_id = {ph()}", (chat_id, user_id))
        row = cursor.fetchone()
        return dict(row) if row else None


def get_renamed_members(chat_id: int) -> Dict[int, tuple]:
    """{user_id: (name here, the account's own name)} of members who were
    renamed, also the ones since put back to their own name."""
    with _cursor() as cursor:
        cursor.execute(f"SELECT user_id, first_name, tg_name, custom_name FROM chat_members "
                       f"WHERE chat_id = {ph()} AND tg_name IS NOT NULL", (chat_id,))
        return {int(r[0]): (r[1], r[2] if r[3] else None) for r in cursor.fetchall()}


def set_member_name(chat_id: int, user_id: int, name: str, *, custom: bool) -> None:
    """Show this member as `name` in this group, also where a copy of the name
    is stored with their games. custom=False: it is their account's own name
    again. dues_entries is append-only and is not among these."""
    p = ph()
    with _cursor(commit=True) as cursor:
        # tg_name stays set after a reset: "was renamed once" (get_renamed_members).
        cursor.execute(f"UPDATE chat_members SET tg_name = CASE WHEN custom_name IS NULL THEN first_name "
                       f"ELSE COALESCE(tg_name, first_name) END, custom_name = {p}, first_name = {p} "
                       f"WHERE chat_id = {p} AND user_id = {p}",
                       (name if custom else None, name, chat_id, user_id))
        mine = f"rollcall_id IN (SELECT id FROM rollcalls WHERE chat_id = {p})"
        cursor.execute(f"UPDATE users SET first_name = {p} WHERE user_id = {p} AND {mine}", (name, user_id, chat_id))
        cursor.execute(f"UPDATE rollcall_teams SET name = {p} WHERE who_key = {p} AND {mine}",
                       (name, f"u{user_id}", chat_id))
        for table, col, who in (("ghost_records", "user_name", "user_id"), ("late_drops", "user_name", "user_id"),
                                ("rollcalls", "collector_name", "collector_uid"),
                                ("game_closures", "collector_name", "collector_uid"),
                                ("web_admins", "tg_name", "tg_user_id")):
            cursor.execute(f"UPDATE {table} SET {col} = {p} WHERE chat_id = {p} AND {who} = {p}",
                           (name, chat_id, user_id))


def rename_push_guest(chat_id: int, old: str, new: str) -> None:
    """A guest's own browser keeps getting their notices under the new name."""
    token = (get_or_create_chat(chat_id) or {}).get("group_web_token")
    if token:
        with _cursor(commit=True) as cursor:
            cursor.execute(f"UPDATE push_subscriptions SET guest_name = {ph()} WHERE group_token = {ph()} "
                           f"AND tg_user_id IS NULL AND LOWER(guest_name) = LOWER({ph()})", (new, token, old))


def mark_link_renamed(chat_id: int, alias_proxy_name: str) -> None:
    with _cursor(commit=True) as cursor:
        cursor.execute(f"UPDATE identity_links SET renamed = 1 WHERE chat_id = {ph()} AND status = 'linked' "
                       f"AND alias_proxy_name = {ph()}", (chat_id, alias_proxy_name))


def rename_guest_on_rollcall(rollcall_id: int, old: str, new: str, rekey) -> None:
    """Re-file a guest under a new name on one open rollcall: their entry and
    their place on the team sheet. rekey(json, old_key, new_key, name)."""
    p = ph()
    old_key, new_key = "p" + old.strip().lower(), "p" + new.strip().lower()
    with _cursor(commit=True) as cursor:
        cursor.execute(f"SELECT name FROM proxy_users WHERE rollcall_id = {p}", (rollcall_id,))
        for name in [r[0] for r in cursor.fetchall() if r[0].casefold() == old.casefold()]:
            cursor.execute(f"UPDATE proxy_users SET name = {p} WHERE rollcall_id = {p} AND name = {p}",
                           (new, rollcall_id, name))
        cursor.execute(f"UPDATE rollcall_teams SET who_key = {p}, name = {p} "
                       f"WHERE rollcall_id = {p} AND who_key = {p}", (new_key, new, rollcall_id, old_key))
        cursor.execute(f"SELECT lineup FROM rollcalls WHERE id = {p}", (rollcall_id,))
        row = cursor.fetchone()
        if row and row[0]:
            cursor.execute(f"UPDATE rollcalls SET lineup = {p} WHERE id = {p}",
                           (rekey(row[0], old_key, new_key, new), rollcall_id))
        cursor.execute(f"SELECT version_no, sheet, lineup FROM rollcall_team_versions WHERE rollcall_id = {p}",
                       (rollcall_id,))
        for no, sheet, lineup in [tuple(r) for r in cursor.fetchall()]:
            cursor.execute(f"UPDATE rollcall_team_versions SET sheet = {p}, lineup = {p} "
                           f"WHERE rollcall_id = {p} AND version_no = {p}",
                           (rekey(sheet, old_key, new_key, new), rekey(lineup, old_key, new_key, new),
                            rollcall_id, no))


def get_guest_games(chat_id: int, names) -> List[Dict]:
    """Every game (open ones too) with one of these guest names on it, newest
    first; `guest` is the name as stored there. Any capitals."""
    want = {(n or "").casefold() for n in names}
    with _cursor() as cursor:
        cursor.execute(
            f"SELECT r.id, r.title, r.finalize_date, r.created_at, r.ended_at, r.timezone, r.is_active, "
            f"r.is_cancelled, pu.name AS guest, pu.status FROM proxy_users pu "
            f"JOIN rollcalls r ON r.id = pu.rollcall_id WHERE r.chat_id = {ph()} ORDER BY r.id DESC", (chat_id,))
        return [r for r in map(dict, cursor.fetchall()) if (r["guest"] or "").casefold() in want]


def refile_guest_marks(chat_id: int, rollcall_id: int, old: str, new: str) -> None:
    """One game's no-show and late mark, moved from one guest to another
    (services/rename.split), with the no-show count that came from it."""
    p = ph()
    with _cursor(commit=True) as cursor:
        cursor.execute(f"SELECT id, proxy_name FROM ghost_events WHERE rollcall_id = {p} "
                       f"AND proxy_name IS NOT NULL", (rollcall_id,))
        events = [r for r in map(dict, cursor.fetchall()) if r["proxy_name"].casefold() == old.casefold()]
        for r in events:
            cursor.execute(f"UPDATE ghost_events SET proxy_name = {p}, user_name = {p} WHERE id = {p}",
                           (new, new, r["id"]))
        cursor.execute(f"UPDATE late_arrivals SET who_key = {p}, proxy_name = {p} "
                       f"WHERE rollcall_id = {p} AND who_key = {p}",
                       ("p" + new.strip().lower(), new, rollcall_id, "p" + old.strip().lower()))
    for _ in events:
        if get_ghost_count_by_proxy_name(chat_id, old) > 0:    # else forgiven or cleared since
            decrement_ghost_count(chat_id, -1, proxy_name=old)
            increment_ghost_count(chat_id, -1, new, proxy_name=new)


def mark_member_inactive(chat_id: int, user_id: int) -> None:
    """Mark a member as no longer in the group (left or kicked)."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            active_val = False if db_type == 'postgresql' else 0
            cursor.execute(f"""
                UPDATE chat_members SET is_active = {ph}
                WHERE chat_id = {ph} AND user_id = {ph}
            """, (active_val, chat_id, user_id))
    except Exception as e:
        logging.exception(f"Error marking member inactive: {e}")


def is_active_chat_member(chat_id: int, user_id: int) -> bool:
    """True if user_id is a currently-active tracked member of this chat
    (not just someone who appears historically in chat_members). Used to
    gate identity merges — see services/identity.link_identities — so a
    merge target must be someone actually still in the group, not merely
    someone who was at some point."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            active_val = True if db_type == 'postgresql' else 1
            cursor.execute(
                f"SELECT 1 FROM chat_members WHERE chat_id = {ph} AND user_id = {ph} AND is_active = {ph}",
                (chat_id, user_id, active_val),
            )
            return cursor.fetchone() is not None
    except Exception as e:
        logging.exception(f"Error checking is_active_chat_member: {e}")
        return False


def get_active_members(chat_id: int) -> List[Dict]:
    """Return all members currently marked active for a chat.

    These are real Telegram users (not proxy users) who have voted at least
    once and have not been detected as having left the group.
    """
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            active_val = True if db_type == 'postgresql' else 1
            cursor.execute(f"""
                SELECT user_id, first_name, username
                FROM chat_members
                WHERE chat_id = {ph} AND is_active = {ph}
                ORDER BY last_seen DESC
            """, (chat_id, active_val))
            return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logging.exception(f"Error getting active members: {e}")
        return []


def get_member_names_for_labels(chat_id: int) -> List[Dict]:
    """Every member the group has had: user_id, first_name, username."""
    ph = "%s" if db_type == "postgresql" else "?"
    with _cursor() as cursor:
        cursor.execute(f"SELECT user_id, first_name, username FROM chat_members WHERE chat_id = {ph}", (chat_id,))
        return [dict(r) for r in cursor.fetchall()]


def get_dues_people(chat_id: int) -> List[Dict]:
    """Everybody the dues ledger names: user_id (None: a guest), member_name."""
    ph = "%s" if db_type == "postgresql" else "?"
    with _cursor() as cursor:
        cursor.execute(f"SELECT DISTINCT user_id, member_name FROM dues_entries WHERE chat_id = {ph}", (chat_id,))
        return [dict(r) for r in cursor.fetchall()]


def get_member_display_info(chat_id: int, user_id: int) -> Optional[Dict]:
    """Return {'first_name': ..., 'username': ...} for a verified user in a chat, or None.

    Used by the web voting layer to enforce the canonical Telegram display name
    and username so that name conflicts are resolved the same way as in-bot voting.
    """
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"SELECT first_name, username FROM chat_members WHERE chat_id = {ph} AND user_id = {ph}",
                (chat_id, user_id),
            )
            row = cursor.fetchone()
            if not row:
                return None
            if isinstance(row, dict):
                return {'first_name': row['first_name'], 'username': row.get('username')}
            return {'first_name': row[0], 'username': row[1]}
    except Exception as e:
        logging.exception(f"Error getting member display info: {e}")
        return None


# ────────────────────────────────────────────────────────────────────────
# api_tokens CRUD (REST API auth — PR 3)
# ────────────────────────────────────────────────────────────────────────

import hashlib  # noqa: E402
import secrets  # noqa: E402


def _hash_token(token: str) -> str:
    """SHA-256 hex digest of an API token. The plaintext is never stored;
    callers verify by hashing the inbound token and looking up by hash.
    Token entropy is high enough (>=128 bits) that no salt is needed.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_api_token() -> str:
    """Generate a new opaque API token. Format: `rc_<32 hex>` (132 bits
    of entropy from secrets). Plaintext is shown to the issuer once."""
    return f"rc_{secrets.token_hex(16)}"


def insert_api_token(
    token_hash: str,
    chat_id: int,
    scopes: str,
    label: str | None = None,
    issued_by_user_id: int | None = None,
    expires_at=None,
) -> None:
    """Persist an issued token's hash, scopes, and metadata. The plaintext
    must NOT be passed here — it's the caller's responsibility to hash."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(f"""
                INSERT INTO api_tokens (token_hash, chat_id, issued_by_user_id,
                                        scopes, label, expires_at)
                VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph})
            """, (token_hash, chat_id, issued_by_user_id, scopes, label, expires_at))
    except Exception as e:
        logging.exception("insert_api_token: failed to persist token for chat %s: %s", chat_id, e)
        raise


def lookup_api_token(token_hash: str) -> Optional[Dict]:
    """Look up a token by its hash. Returns a dict with chat_id, scopes
    (parsed to a list), label, expires_at, revoked_at — or None if no
    matching token, the token is revoked, or it has expired.

    Also bumps `last_used_at` as a side effect when a hit is returned, so
    operators can audit token activity via the same row."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(f"""
                SELECT chat_id, issued_by_user_id, scopes, label,
                       created_at, expires_at, last_used_at, revoked_at, app_key,
                       allowed_ips
                FROM api_tokens
                WHERE token_hash = {ph}
            """, (token_hash,))
            row = cursor.fetchone()
            if row is None:
                return None

            d = dict(row)
            # Revoked or expired tokens act as non-existent for auth purposes.
            if d.get("revoked_at") is not None:
                return None
            expires_at = d.get("expires_at")
            if expires_at is not None:
                # PG returns datetime; SQLite returns string. Coerce to compare.
                from datetime import datetime, timezone
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                try:
                    if isinstance(expires_at, str):
                        # SQLite stores datetimes as strings. Callers that pass a
                        # tz-aware expires_at (e.g. api/routes/auth.py's Mini App
                        # token: datetime.now(timezone.utc) + timedelta(...)) get
                        # str()'d with a "+00:00" offset suffix — none of the
                        # naive strptime formats below match that, so try
                        # fromisoformat first (handles the offset directly; needs
                        # "T" not " " before Python 3.11, but this repo targets
                        # 3.12 where either separator works).
                        parsed = None
                        try:
                            parsed = datetime.fromisoformat(expires_at)
                            if parsed.tzinfo is not None:
                                parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
                        except ValueError:
                            # SQLite stores naive datetimes as strings (datetime.__str__
                            # gives "YYYY-MM-DD HH:MM:SS.ffffff"). Try all plausible formats.
                            for fmt in (
                                "%Y-%m-%d %H:%M:%S.%f",
                                "%Y-%m-%d %H:%M:%S",
                                "%Y-%m-%dT%H:%M:%SZ",
                                "%Y-%m-%dT%H:%M:%S",
                                "%Y-%m-%dT%H:%M:%S.%fZ",
                                "%Y-%m-%dT%H:%M:%S.%f",
                            ):
                                try:
                                    parsed = datetime.strptime(expires_at, fmt).replace(tzinfo=None)
                                    break
                                except ValueError:
                                    continue
                        # Unparseable expiry → treat as expired (safe default).
                        if parsed is None:
                            return None
                    else:
                        parsed = expires_at
                    if parsed is not None and parsed < now:
                        return None
                    d["expires_at_parsed"] = parsed
                except Exception:
                    logging.exception("api_token expiry parse failed; treating as expired")
                    return None

            # Bump last_used_at. Best-effort — don't fail the lookup if it fails.
            try:
                cursor.execute(f"""
                    UPDATE api_tokens SET last_used_at = CURRENT_TIMESTAMP
                    WHERE token_hash = {ph}
                """, (token_hash,))
            except Exception:
                logging.exception("api_token last_used_at update failed")

            d["scopes"] = [s.strip() for s in (d.get("scopes") or "").split(",") if s.strip()]
            return d
    except Exception:
        logging.exception("lookup_api_token failed")
        return None


def list_api_tokens(chat_id: int) -> List[Dict]:
    """List all tokens issued for a chat (active + revoked + expired).
    Useful for the admin token-management surface. token_hash is included
    so revocation by hash works."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(f"""
                SELECT token_hash, issued_by_user_id, scopes, label,
                       created_at, expires_at, last_used_at, revoked_at, app_key,
                       partner, contact, agreement_ref, allowed_ips, last_used_ip,
                       rotated_to
                FROM api_tokens
                WHERE chat_id = {ph}
                ORDER BY created_at DESC
            """, (chat_id,))
            return [dict(row) for row in cursor.fetchall()]
    except Exception:
        logging.exception("list_api_tokens failed")
        return []


def revoke_api_token(token_hash: str) -> bool:
    """Mark a token as revoked (sets revoked_at). Returns True if a row
    was modified, False if no such token (or already revoked)."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(f"""
                UPDATE api_tokens
                SET revoked_at = CURRENT_TIMESTAMP
                WHERE token_hash = {ph} AND revoked_at IS NULL
            """, (token_hash,))
            affected = cursor.rowcount
            return bool(affected)
    except Exception:
        logging.exception("revoke_api_token failed")
        return False


# ── Web presence / view-count helpers ────────────────────────────────────────

def increment_group_view_count(group_token: str) -> int:
    """Upsert a view-count row for group_token and return the new total."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            if db_type == 'postgresql':
                cursor.execute(f"""
                    INSERT INTO web_view_stats (group_token, view_count, last_viewed_at)
                    VALUES ({ph}, 1, CURRENT_TIMESTAMP)
                    ON CONFLICT (group_token)
                    DO UPDATE SET view_count = web_view_stats.view_count + 1,
                                  last_viewed_at = CURRENT_TIMESTAMP
                    RETURNING view_count
                """, (group_token,))
                row = cursor.fetchone()
                count = int(row[0] if row else 1)
            else:
                cursor.execute(f"""
                    INSERT INTO web_view_stats (group_token, view_count, last_viewed_at)
                    VALUES ({ph}, 1, CURRENT_TIMESTAMP)
                    ON CONFLICT (group_token)
                    DO UPDATE SET view_count = view_count + 1,
                                  last_viewed_at = CURRENT_TIMESTAMP
                """, (group_token,))
                cursor.execute(f"SELECT view_count FROM web_view_stats WHERE group_token = {ph}", (group_token,))
                row = cursor.fetchone()
                count = int(row[0] if row else 1)
            return count
    except Exception:
        logging.exception("increment_group_view_count failed")
        return 0


def get_group_view_count(group_token: str) -> int:
    """Return the total view count for group_token (0 if none recorded yet)."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"SELECT view_count FROM web_view_stats WHERE group_token = {ph}",
                (group_token,),
            )
            row = cursor.fetchone()
            return int(row[0] if row else 0)
    except Exception:
        logging.exception("get_group_view_count failed")
        return 0


def get_system_config(key: str) -> Optional[str]:
    """Return a value from system_config, or None if not set."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(f"SELECT value FROM system_config WHERE key = {ph}", (key,))
            row = cursor.fetchone()
            if row is None:
                return None
            return row[0] if not isinstance(row, dict) else row['value']
    except Exception:
        logging.exception("get_system_config failed for key=%s", key)
        return None


def get_system_configs(prefix: str) -> Dict[str, str]:
    """Every stored value whose key starts with `prefix`."""
    with _cursor() as cursor:
        cursor.execute(f"SELECT key, value FROM system_config WHERE key LIKE {ph()}", (prefix + "%",))
        rows = [dict(r) for r in cursor.fetchall()]
    return {r["key"]: r["value"] for r in rows if r["key"].startswith(prefix)}


def set_system_config(key: str, value: str) -> None:
    """Upsert a key/value pair in system_config."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            if db_type == 'postgresql':
                cursor.execute(f"""
                    INSERT INTO system_config (key, value, updated_at)
                    VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = CURRENT_TIMESTAMP
                """, (key, value))
            else:
                cursor.execute(f"""
                    INSERT OR REPLACE INTO system_config (key, value, updated_at)
                    VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
                """, (key, value))
    except Exception:
        logging.exception("set_system_config failed for key=%s", key)


def delete_system_config_before(prefixes, cutoff_utc: str) -> int:
    """Delete system_config rows whose key starts with one of `prefixes` and
    that were last written before `cutoff_utc` ('YYYY-MM-DD HH:MM:SS').
    SUBSTR, not LIKE: the prefixes contain '_', a LIKE wildcard."""
    prefixes = list(prefixes)
    if not prefixes:
        return 0
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            match = " OR ".join([f"SUBSTR(key, 1, {ph}) = {ph}"] * len(prefixes))
            params = [x for p in prefixes for x in (len(p), p)]
            cursor.execute(
                f"DELETE FROM system_config WHERE ({match}) AND updated_at < {ph}",
                (*params, cutoff_utc))
            return cursor.rowcount or 0
    except Exception:
        logging.exception("delete_system_config_before failed")
        return 0


def save_push_subscription(group_token: str, endpoint: str, p256dh: str, auth: str,
                           tg_user_id: Optional[int] = None, guest_name: Optional[str] = None) -> None:
    """Upsert this browser's subscription to ONE group. Re-activates if previously unsubscribed.

    Other groups the same browser follows have their own rows and are untouched.
    guest_name: the name a guest votes under here; None keeps what's stored.
    """
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            if db_type == 'postgresql':
                cursor.execute(f"""
                    INSERT INTO push_subscriptions (group_token, endpoint, p256dh, auth, active, tg_user_id, guest_name)
                    VALUES ({ph}, {ph}, {ph}, {ph}, TRUE, {ph}, {ph})
                    ON CONFLICT (endpoint, group_token) DO UPDATE SET
                        p256dh      = EXCLUDED.p256dh,
                        auth        = EXCLUDED.auth,
                        active      = TRUE,
                        tg_user_id  = COALESCE(EXCLUDED.tg_user_id, push_subscriptions.tg_user_id),
                        guest_name  = COALESCE(EXCLUDED.guest_name, push_subscriptions.guest_name),
                        created_at  = CURRENT_TIMESTAMP
                """, (group_token, endpoint, p256dh, auth, tg_user_id, guest_name))
            else:
                # A real upsert, NOT `INSERT OR REPLACE`: that deletes and
                # re-inserts the row, so a re-subscribe without an id_token
                # (bell tapped before signing in) wiped the stored tg_user_id
                # and the member silently stopped getting personal pushes.
                # Same trap set_web_admin fell into with `role`.
                cursor.execute(f"""
                    INSERT INTO push_subscriptions (group_token, endpoint, p256dh, auth, active, tg_user_id, guest_name)
                    VALUES ({ph}, {ph}, {ph}, {ph}, 1, {ph}, {ph})
                    ON CONFLICT (endpoint, group_token) DO UPDATE SET
                        p256dh      = excluded.p256dh,
                        auth        = excluded.auth,
                        active      = 1,
                        tg_user_id  = COALESCE(excluded.tg_user_id, push_subscriptions.tg_user_id),
                        guest_name  = COALESCE(excluded.guest_name, push_subscriptions.guest_name),
                        created_at  = CURRENT_TIMESTAMP
                """, (group_token, endpoint, p256dh, auth, tg_user_id, guest_name))
    except Exception:
        logging.exception("save_push_subscription failed")


def get_push_subscriptions(group_token: str) -> List[Dict]:
    """Return all active push subscriptions for a group.

    tg_user_id is None for a subscriber who never signed in on that device.
    """
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            active_val = 'TRUE' if db_type == 'postgresql' else '1'
            cursor.execute(
                f"SELECT endpoint, p256dh, auth, tg_user_id, guest_name FROM push_subscriptions WHERE group_token = {ph} AND active = {active_val}",
                (group_token,)
            )
            rows = cursor.fetchall()
            result = []
            for row in rows:
                if isinstance(row, dict):
                    result.append({'endpoint': row['endpoint'], 'p256dh': row['p256dh'], 'auth': row['auth'],
                                   'tg_user_id': row['tg_user_id'], 'guest_name': row['guest_name']})
                else:
                    result.append({'endpoint': row[0], 'p256dh': row[1], 'auth': row[2], 'tg_user_id': row[3],
                                   'guest_name': row[4]})
            return result
    except Exception:
        logging.exception("get_push_subscriptions failed")
        return []


def is_push_subscribed(endpoint: str, group_token: str) -> bool:
    """Whether this browser currently gets this group's notifications."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            active_val = 'TRUE' if db_type == 'postgresql' else '1'
            cursor.execute(
                f"SELECT 1 FROM push_subscriptions WHERE endpoint = {ph} AND group_token = {ph} AND active = {active_val}",
                (endpoint, group_token),
            )
            return cursor.fetchone() is not None
    except Exception:
        logging.exception("is_push_subscribed failed")
        return False


def link_push_endpoint(endpoint: str, tg_user_id: int) -> int:
    """Attach a now-verified identity to every group this browser follows.

    Signing in happens on one group's page, but the device may have turned on
    the bell in several. Only fills rows with no identity yet: a row already
    linked to someone stays theirs (re-pointing it is what a later explicit
    subscribe, signed in, is for). Returns rows updated.
    """
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"UPDATE push_subscriptions SET tg_user_id = {ph} WHERE endpoint = {ph} AND tg_user_id IS NULL",
                (tg_user_id, endpoint),
            )
            return cursor.rowcount
    except Exception:
        logging.exception("link_push_endpoint failed")
        return 0


def delete_push_subscription(endpoint: str, group_token: Optional[str] = None) -> bool:
    """Mark a push subscription inactive. Returns whether a row matched.

    `group_token` scopes the change to one group's subscriptions. Pass it for
    anything a request can reach: the unsubscribe endpoint is unauthenticated
    (a browser that has revoked its push permission must be able to clean up
    without a valid login), so the group token in the URL is the only thing
    bounding what the caller may touch — and without it in the WHERE clause,
    any group's public link could cancel a subscription belonging to a
    different group.

    Omit it only for server-initiated pruning, where the push provider has
    told us the endpoint is gone and it is dead in every group at once.
    """
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            false_val = 'FALSE' if db_type == 'postgresql' else '0'
            sql = f"UPDATE push_subscriptions SET active = {false_val} WHERE endpoint = {ph}"
            params = [endpoint]
            if group_token is not None:
                sql += f" AND group_token = {ph}"
                params.append(group_token)
            cursor.execute(sql, tuple(params))
            return cursor.rowcount > 0
    except Exception:
        logging.exception("delete_push_subscription failed")
        return False


def create_web_verify_token(code: str, expires_at: "datetime", merge_from_uid: Optional[int] = None) -> None:
    """Store a new one-time verification code. `merge_from_uid`: the email
    account asking to be joined to whoever approves it (not a sign-in)."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"INSERT INTO web_verify_tokens (code, expires_at, merge_from_uid) VALUES ({ph}, {ph}, {ph})",
                (code, expires_at.isoformat(), merge_from_uid),
            )
    except Exception:
        logging.exception("create_web_verify_token failed")


def mark_web_verify_token(code: str, tg_user_id: int, tg_name: str, tg_username: Optional[str] = None) -> bool:
    """Bot calls this once the user opens the deep link. Returns True if code was found and unmarked."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            now = _utcnow_naive().isoformat()
            cursor.execute(
                f"UPDATE web_verify_tokens SET tg_user_id={ph}, tg_name={ph}, tg_username={ph} "
                f"WHERE code={ph} AND tg_user_id IS NULL AND used_at IS NULL AND expires_at > {ph}",
                (tg_user_id, tg_name, tg_username, code, now),
            )
            updated = cursor.rowcount > 0
            return updated
    except Exception:
        logging.exception("mark_web_verify_token failed")
        return False


def refuse_web_verify_token(code: str) -> None:
    """They tapped No: the code is dead, so the waiting page can say so."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(f"UPDATE web_verify_tokens SET used_at={ph} WHERE code={ph} AND tg_user_id IS NULL "
                           f"AND used_at IS NULL", (_utcnow_naive().isoformat(), code))
    except Exception:
        logging.exception("refuse_web_verify_token failed")


def get_web_verify_token(code: str) -> Optional[Dict]:
    """Return the token row if it exists and is not expired, else None."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            now = _utcnow_naive().isoformat()
            cursor.execute(
                f"SELECT code, tg_user_id, tg_name, tg_username, used_at, merge_from_uid FROM web_verify_tokens "
                f"WHERE code={ph} AND expires_at > {ph}",
                (code, now),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            if isinstance(row, dict):
                return dict(row)
            return {'code': row[0], 'tg_user_id': row[1], 'tg_name': row[2], 'tg_username': row[3], 'used_at': row[4],
                    'merge_from_uid': row[5]}
    except Exception:
        logging.exception("get_web_verify_token failed")
        return None


def consume_web_verify_token(code: str) -> Optional[Dict]:
    """Mark the token used and return {tg_user_id, tg_name}, or None if not ready."""
    conn = get_connection()
    cursor = None
    try:
        cursor = conn.cursor()
        ph = '%s' if db_type == 'postgresql' else '?'
        now = _utcnow_naive().isoformat()
        cursor.execute(
            f"UPDATE web_verify_tokens SET used_at={ph} "
            f"WHERE code={ph} AND tg_user_id IS NOT NULL AND used_at IS NULL AND expires_at > {ph}",
            (now, code, now),
        )
        if cursor.rowcount == 0:
            conn.commit()
            return None
        conn.commit()
        cursor.execute(
            f"SELECT tg_user_id, tg_name, tg_username FROM web_verify_tokens WHERE code={ph}",
            (code,),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        if isinstance(row, dict):
            return {'tg_user_id': row['tg_user_id'], 'tg_name': row['tg_name'], 'tg_username': row.get('tg_username')}
        return {'tg_user_id': row[0], 'tg_name': row[1], 'tg_username': row[2]}
    except Exception:
        conn.rollback()
        logging.exception("consume_web_verify_token failed")
        return None
    finally:
        if cursor is not None:
            cursor.close()
        if db_type == 'postgresql':
            release_connection(conn)


def upsert_member_login_token(user_id: int, token_hash: str,
                              first_name: Optional[str] = None,
                              username: Optional[str] = None) -> bool:
    """Store (or replace) a user's persistent login code hash — /mytoken
    reissues by overwriting, so exactly one code is active per user."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            if db_type == 'postgresql':
                cursor.execute(
                    f"INSERT INTO member_login_tokens (user_id, token_hash, first_name, username) "
                    f"VALUES ({ph},{ph},{ph},{ph}) "
                    f"ON CONFLICT (user_id) DO UPDATE SET token_hash = EXCLUDED.token_hash, "
                    f"first_name = EXCLUDED.first_name, username = EXCLUDED.username, "
                    f"created_at = NOW(), last_used_at = NULL",
                    (user_id, token_hash, first_name, username),
                )
            else:
                cursor.execute(
                    f"INSERT OR REPLACE INTO member_login_tokens "
                    f"(user_id, token_hash, first_name, username) VALUES ({ph},{ph},{ph},{ph})",
                    (user_id, token_hash, first_name, username),
                )
        return True
    except Exception:
        logging.exception("upsert_member_login_token failed")
        return False


def get_member_login_token_by_hash(token_hash: str) -> Optional[Dict]:
    """Look up a login-code hash. Returns {user_id, first_name, username} or None."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"SELECT user_id, first_name, username FROM member_login_tokens "
                f"WHERE token_hash = {ph}",
                (token_hash,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            if isinstance(row, dict):
                return {'user_id': row['user_id'], 'first_name': row['first_name'],
                        'username': row['username']}
            return {'user_id': row[0], 'first_name': row[1], 'username': row[2]}
    except Exception:
        logging.exception("get_member_login_token_by_hash failed")
        return None


def touch_member_login_token(user_id: int) -> None:
    """Stamp last_used_at on a successful code redemption."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"UPDATE member_login_tokens SET last_used_at = {ph} WHERE user_id = {ph}",
                (_utcnow_naive().isoformat(), user_id),
            )
    except Exception:
        logging.exception("touch_member_login_token failed")


def delete_member_login_token(user_id: int) -> bool:
    """Revoke a user's login code (/mytoken off). True if one existed."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"DELETE FROM member_login_tokens WHERE user_id = {ph}",
                (user_id,),
            )
            return cursor.rowcount > 0
    except Exception:
        logging.exception("delete_member_login_token failed")
        return False


def set_web_admin(chat_id: int, tg_user_id: int, tg_name: str) -> None:
    """Upsert a web admin for a chat (called when admin runs /weblink)."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            if db_type == 'postgresql':
                cursor.execute(
                    f"INSERT INTO web_admins (chat_id, tg_user_id, tg_name) VALUES ({ph},{ph},{ph}) "
                    f"ON CONFLICT (chat_id, tg_user_id) DO UPDATE SET tg_name = EXCLUDED.tg_name, added_at = NOW()",
                    (chat_id, tg_user_id, tg_name),
                )
            else:
                # NOT "INSERT OR REPLACE": that deletes the existing row and
                # inserts a fresh one, silently resetting `role` to its default
                # (and `added_at` to now) every time an admin ran /weblink.
                # An upsert updates in place and leaves the rest alone.
                cursor.execute(
                    f"INSERT INTO web_admins (chat_id, tg_user_id, tg_name) VALUES ({ph},{ph},{ph}) "
                    f"ON CONFLICT (chat_id, tg_user_id) DO UPDATE SET tg_name = excluded.tg_name",
                    (chat_id, tg_user_id, tg_name),
                )
    except Exception:
        logging.exception("set_web_admin failed")


def get_web_admin_chats(tg_user_id: int) -> List[int]:
    """Return every chat_id where this Telegram user is a cached web admin.

    Used to offer a group picker on Telegram-based admin console sign-in
    without needing a live Telegram call per candidate chat — the picker
    list itself is allowed to trust the cache; the actual admin grant is
    still live-verified (see api/web_admin.py) once a chat is selected.
    """
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(f"SELECT chat_id FROM web_admins WHERE tg_user_id={ph}", (tg_user_id,))
            return [r[0] if not isinstance(r, dict) else r['chat_id'] for r in cursor.fetchall()]
    except Exception:
        logging.exception("get_web_admin_chats failed")
        return []


def is_web_admin(chat_id: int, tg_user_id: int) -> bool:
    """Return True if the user is a cached web admin for this chat."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"SELECT 1 FROM web_admins WHERE chat_id={ph} AND tg_user_id={ph}",
                (chat_id, tg_user_id),
            )
            return cursor.fetchone() is not None
    except Exception:
        logging.exception("is_web_admin failed")
        return False


def get_web_admin_role(chat_id: int, tg_user_id: int) -> Optional[str]:
    """'owner', 'admin', or None if this user has no grant in the chat."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"SELECT role FROM web_admins WHERE chat_id={ph} AND tg_user_id={ph}",
                (chat_id, tg_user_id),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return (row['role'] if isinstance(row, dict) else row[0]) or 'admin'
    except Exception:
        logging.exception("get_web_admin_role failed")
        return None


def set_web_admin_role(chat_id: int, tg_user_id: int, role: str) -> bool:
    """Set a grant's role. Returns False if there was no grant to update.

    Deliberately dumb — the "who may do this" and "don't remove the last
    owner" rules live in services/admin.py, so every caller gets them.
    """
    if role not in ('owner', 'admin'):
        raise ValueError(f"set_web_admin_role: invalid role '{role}'")
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"UPDATE web_admins SET role={ph} WHERE chat_id={ph} AND tg_user_id={ph}",
                (role, chat_id, tg_user_id),
            )
            return cursor.rowcount > 0
    except Exception:
        logging.exception("set_web_admin_role failed")
        return False


def list_web_admins(chat_id: int) -> List[Dict]:
    """Every grant in a chat, owners first then by when they were added."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"""SELECT tg_user_id, tg_name, COALESCE(role,'admin') AS role, added_at
                    FROM web_admins WHERE chat_id={ph}
                    ORDER BY CASE WHEN COALESCE(role,'admin')='owner' THEN 0 ELSE 1 END, id""",
                (chat_id,),
            )
            return [dict(r) for r in cursor.fetchall()]
    except Exception:
        logging.exception("list_web_admins failed")
        return []


def count_web_admin_owners(chat_id: int) -> int:
    """How many owners a chat has — the guard against demoting the last one."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"SELECT COUNT(*) FROM web_admins WHERE chat_id={ph} AND role='owner'",
                (chat_id,),
            )
            row = cursor.fetchone()
            return int((row[0] if not isinstance(row, dict) else list(row.values())[0]) or 0)
    except Exception:
        logging.exception("count_web_admin_owners failed")
        return 0


def revoke_web_admin(chat_id: int, tg_user_id: int) -> None:
    """Clear a cached web admin — called when a live Telegram admin-status
    recheck finds the user is no longer an admin/creator of the chat. Without
    this, web-admin status (granted correctly at the time) never expired even
    after the person lost their real Telegram admin role."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"DELETE FROM web_admins WHERE chat_id={ph} AND tg_user_id={ph}",
                (chat_id, tg_user_id),
            )
    except Exception:
        logging.exception("revoke_web_admin failed")


def get_vote_times(chat_id: int, since: str) -> List[Dict]:
    """When members voted: each member's first vote per rollcall since
    `since` (UTC 'YYYY-MM-DD HH:MM:SS'), with the rollcall's timezone so the
    caller can bucket in local time. Proxies are excluded — someone else
    typed those, so their time says nothing about when members vote."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(f"""
                SELECT u.created_at, r.timezone
                FROM users u JOIN rollcalls r ON r.id = u.rollcall_id
                WHERE r.chat_id = {ph} AND u.created_at >= {ph}
            """, (chat_id, since))
            return [{'at': (row['created_at'] if isinstance(row, dict) else row[0]),
                     'tz': (row['timezone'] if isinstance(row, dict) else row[1])}
                    for row in cursor.fetchall()]
    except Exception:
        logging.exception("get_vote_times failed")
        return []


def get_response_times(chat_id: int) -> List[Dict]:
    """Every member's first-vote delay, one row per (member, rollcall).

    users.created_at is set once, on a member's first vote, and survives
    every later vote change (the upsert only touches updated_at), so
    created_at minus the rollcall's own created_at is how long they took.
    Open rollcalls count too — a first vote never changes once cast, and
    leaving them out hid this week's fastest vote until the game closed.
    Oldest rollcall first, so callers can take the latest display name.
    """
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            if db_type == 'postgresql':
                secs = "EXTRACT(EPOCH FROM (u.created_at - r.created_at))::bigint"
            else:
                # ROUND, not a bare CAST: julianday is a float, so a 1s gap
                # comes out as 0.99999… and truncating it read as 0s.
                secs = "CAST(ROUND((julianday(u.created_at) - julianday(r.created_at)) * 86400) AS INTEGER)"
            cursor.execute(f"""
                SELECT u.user_id, u.first_name, u.username, {secs} AS seconds
                FROM users u
                JOIN rollcalls r ON u.rollcall_id = r.id
                WHERE r.chat_id = {ph}
                  AND u.created_at >= r.created_at
                ORDER BY r.created_at ASC, r.id ASC
            """, (chat_id,))
            out = []
            for row in cursor.fetchall():
                r = row if isinstance(row, dict) else {
                    'user_id': row[0], 'first_name': row[1], 'username': row[2], 'seconds': row[3]}
                if r['seconds'] is None:
                    continue
                out.append({
                    'user_id': int(r['user_id']),
                    'first_name': r['first_name'] or '',
                    'username': r['username'] or '',
                    'seconds': max(0, int(r['seconds'])),
                })
            return out
    except Exception:
        logging.exception("get_response_times failed")
        return []


# ── Scheduled rollcalls ────────────────────────────────────────────────────────

def create_scheduled_rollcall(
    chat_id: int,
    title: str,
    scheduled_at: str,  # ISO datetime string (UTC)
    created_by_uid: int,
    created_by_name: str,
) -> int:
    """Create a one-shot scheduled rollcall. Returns the new row id."""
    conn = get_connection()
    cursor = None
    try:
        cursor = conn.cursor()
        ph = "%s" if db_type == "postgresql" else "?"
        now = _utcnow_naive().strftime("%Y-%m-%dT%H:%M:%SZ")
        cursor.execute(
            f"INSERT INTO scheduled_rollcalls (chat_id, title, scheduled_at, created_by_uid, created_by_name, created_at)"
            f" VALUES ({ph},{ph},{ph},{ph},{ph},{ph})",
            (chat_id, title, scheduled_at, created_by_uid, created_by_name, now),
        )
        conn.commit()
        if db_type == "postgresql":
            cursor.execute("SELECT lastval()")
        else:
            cursor.execute("SELECT last_insert_rowid()")
        return cursor.fetchone()[0]
    except Exception:
        logging.exception("create_scheduled_rollcall failed")
        conn.rollback()
        raise
    finally:
        if cursor is not None:
            cursor.close()
        if db_type == "postgresql":
            release_connection(conn)


def get_pending_scheduled_rollcalls() -> List[Dict]:
    """Return all unfired scheduled rollcalls whose fire time has passed (UTC)."""
    try:
        with _cursor() as cursor:
            now = _utcnow_naive().strftime("%Y-%m-%dT%H:%M:%SZ")
            if db_type == "postgresql":
                cursor.execute(
                    "SELECT * FROM scheduled_rollcalls WHERE is_fired = FALSE AND scheduled_at <= %s ORDER BY scheduled_at",
                    (now,),
                )
            else:
                cursor.execute(
                    "SELECT * FROM scheduled_rollcalls WHERE is_fired = 0 AND scheduled_at <= ? ORDER BY scheduled_at",
                    (now,),
                )
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
    except Exception:
        logging.exception("get_pending_scheduled_rollcalls failed")
        return []


def get_upcoming_scheduled_rollcalls(chat_id: int) -> List[Dict]:
    """Return unfired future scheduled rollcalls for a chat, sorted by fire time."""
    try:
        with _cursor() as cursor:
            if db_type == "postgresql":
                cursor.execute(
                    "SELECT * FROM scheduled_rollcalls WHERE chat_id = %s AND is_fired = FALSE ORDER BY scheduled_at",
                    (chat_id,),
                )
            else:
                cursor.execute(
                    "SELECT * FROM scheduled_rollcalls WHERE chat_id = ? AND is_fired = 0 ORDER BY scheduled_at",
                    (chat_id,),
                )
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
    except Exception:
        logging.exception("get_upcoming_scheduled_rollcalls failed")
        return []


def mark_scheduled_rollcall_fired(row_id: int) -> bool:
    """Claim this row as fired. Guarded by `AND is_fired = FALSE/0` — a
    compare-and-swap so two overlapping scheduler processes (e.g. a brief
    rolling-restart overlap) can't both read the row as pending and both
    fire it; only the first UPDATE to land wins, and rowcount==0 tells the
    loser to back off instead of creating a duplicate rollcall."""
    try:
        with _cursor(commit=True) as cursor:
            now = _utcnow_naive().strftime("%Y-%m-%dT%H:%M:%SZ")
            if db_type == "postgresql":
                cursor.execute(
                    "UPDATE scheduled_rollcalls SET is_fired = TRUE, fired_at = %s "
                    "WHERE id = %s AND is_fired = FALSE",
                    (now, row_id),
                )
            else:
                cursor.execute(
                    "UPDATE scheduled_rollcalls SET is_fired = 1, fired_at = ? "
                    "WHERE id = ? AND is_fired = 0",
                    (now, row_id),
                )
            return cursor.rowcount > 0
    except Exception:
        logging.exception("mark_scheduled_rollcall_fired failed")
        return False


def delete_scheduled_rollcall(row_id: int, chat_id: int) -> bool:
    """Delete an unfired scheduled rollcall. Returns True if a row was deleted."""
    try:
        with _cursor(commit=True) as cursor:
            if db_type == "postgresql":
                cursor.execute(
                    "DELETE FROM scheduled_rollcalls WHERE id = %s AND chat_id = %s AND is_fired = FALSE",
                    (row_id, chat_id),
                )
            else:
                cursor.execute(
                    "DELETE FROM scheduled_rollcalls WHERE id = ? AND chat_id = ? AND is_fired = 0",
                    (row_id, chat_id),
                )
            deleted = cursor.rowcount > 0
            return deleted
    except Exception:
        logging.exception("delete_scheduled_rollcall failed")
        return False


# ── Dues & Treasury ──────────────────────────────────────────────────────────
# dues_entries and fund_transactions are APPEND-ONLY: the only writers are the
# INSERT helpers below. Corrections must be compensating entries so the money
# history stays fully reconstructable (see CLAUDE.md).

def _dues_now() -> str:
    return _utcnow_naive().strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_ledger_ts(ts: str) -> str:
    """Rewrite a UTC "YYYY-MM-DD HH:MM:SS" bound into _dues_now()'s form so it
    compares correctly, as text, against ledger created_at values. Already
    ledger-shaped (or unrecognised) input passes through unchanged."""
    s = str(ts)
    if len(s) == 19 and s[10] == " ":
        return f"{s[:10]}T{s[11:]}Z"
    return s


# ── Money rows: whole rupees before 2026-12-27, paise after (money.py) ────────

CLOSURE_MONEY = ("ground_cost", "subsidy", "per_head", "rounding_step", "remainder")


def _paise_mark(chat_id: int):
    """What a money row written now carries in `paise`. Read before opening
    the write cursor."""
    import money
    return 1 if money._group(chat_id)[1] else None


# One row's amount in its group's present unit, in SQL: the group's own mark
# decides, so nothing is cached, guessed or created by a read.
_AMOUNT = ("(CASE WHEN paise IS NULL AND chat_id IN (SELECT chat_id FROM chats WHERE paise = 1 "
           "AND COALESCE(currency, 'INR') = 'INR') THEN amount * 100 ELSE amount END)")


def _money_rows(rows, fields=("amount",)) -> List[Dict]:
    """Rows as dicts with their amounts in the group's present unit."""
    import money
    out, scales = [], {}
    for r in rows:
        r = dict(r)
        if r.get("paise") is None:
            chat = r["chat_id"]
            k = scales.setdefault(chat, money.old_row_scale(chat))
            if k != 1:
                for f in fields:
                    if r.get(f) is not None:
                        r[f] = int(r[f]) * k
        out.append(r)
    return out


def _closure_row(row) -> Optional[Dict]:
    return _money_rows([row], CLOSURE_MONEY)[0] if row else None


def create_game_closure(
    chat_id: int,
    rollcall_id: int,
    title: str,
    ground_cost: int,
    in_count: int,
    subsidy: int,
    per_head: int,
    rounding_step: int,
    remainder: int,
    closed_by_uid: int,
    closed_by_name: str,
    collector_uid: int = None,
    collector_name: str = None,
    collector_paid_ground: int = 0,
    collector_upi: str = None,
) -> int:
    """Create the financial-close record for a game. Raises on duplicate
    rollcall_id (UNIQUE constraint) — that is the double-close guard."""
    mark = _paise_mark(chat_id)
    try:
        with _cursor(commit=True) as cur:
            ph = "%s" if db_type == "postgresql" else "?"
            cur.execute(
                f"INSERT INTO game_closures (chat_id, rollcall_id, title, ground_cost, in_count,"
                f" subsidy, per_head, rounding_step, remainder, collector_uid, collector_name,"
                f" collector_paid_ground, collector_upi, closed_by_uid, closed_by_name, created_at, paise)"
                f" VALUES ({','.join([ph] * 17)})",
                (chat_id, rollcall_id, title, ground_cost, in_count, subsidy, per_head,
                 rounding_step, remainder, collector_uid, collector_name,
                 collector_paid_ground, collector_upi, closed_by_uid, closed_by_name, _dues_now(), mark),
            )
            if db_type == "postgresql":
                cur.execute("SELECT lastval()")
            else:
                cur.execute("SELECT last_insert_rowid()")
            return cur.fetchone()[0]
    except Exception:
        logging.exception("create_game_closure failed")
        raise


def write_game_closure_batch(
    closure: Dict,
    dues_entries: List[Dict],
    fund_transactions: List[Dict],
) -> int:
    """Atomically write a game's financial close: the closure row, every
    member share/reimbursement dues_entries row, and every fund_transactions
    row, in ONE transaction/commit. A failure at any point rolls back
    everything — a game is never left "closed" (game_closures row present,
    blocking re-close via the UNIQUE(rollcall_id) constraint) with some or
    all of its dues rows missing.

    closure: dict with the same fields as create_game_closure's params
      (chat_id, rollcall_id, title, ground_cost, in_count, subsidy, per_head,
      rounding_step, remainder, closed_by_uid, closed_by_name, and optional
      collector_uid/collector_name/collector_paid_ground/collector_upi).
    dues_entries: list of dicts, each with add_dues_entry's params (chat_id,
      rollcall_id, user_id, member_name, entry_type, amount, memo,
      created_by_uid, created_by_name).
    fund_transactions: list of dicts, each with add_fund_transaction's params
      (chat_id, rollcall_id, txn_type, amount, description, created_by_uid,
      created_by_name).

    All rows share one created_at timestamp (computed once) — they represent
    a single atomic financial event. Returns the new game_closures.id.
    """
    mark = _paise_mark(closure["chat_id"])
    try:
        with _cursor(commit=True) as cur:
            ph = "%s" if db_type == "postgresql" else "?"
            now = _dues_now()

            cur.execute(
                f"INSERT INTO game_closures (chat_id, rollcall_id, title, ground_cost, in_count,"
                f" subsidy, per_head, rounding_step, remainder, collector_uid, collector_name,"
                f" collector_paid_ground, collector_upi, closed_by_uid, closed_by_name, created_at, paise)"
                f" VALUES ({','.join([ph] * 17)})",
                (closure["chat_id"], closure["rollcall_id"], closure["title"], closure["ground_cost"],
                 closure["in_count"], closure["subsidy"], closure["per_head"], closure["rounding_step"],
                 closure["remainder"], closure.get("collector_uid"), closure.get("collector_name"),
                 closure.get("collector_paid_ground", 0), closure.get("collector_upi"),
                 closure["closed_by_uid"], closure["closed_by_name"], now, mark),
            )
            if db_type == "postgresql":
                cur.execute("SELECT lastval()")
            else:
                cur.execute("SELECT last_insert_rowid()")
            closure_id = cur.fetchone()[0]

            for e in dues_entries:
                cur.execute(
                    f"INSERT INTO dues_entries (chat_id, rollcall_id, user_id, member_name,"
                    f" entry_type, amount, memo, created_by_uid, created_by_name, created_at, paise)"
                    f" VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph})",
                    (e["chat_id"], e["rollcall_id"], e["user_id"], e["member_name"],
                     e["entry_type"], e["amount"], e.get("memo"), e["created_by_uid"],
                     e["created_by_name"], now, mark),
                )

            for t in fund_transactions:
                cur.execute(
                    f"INSERT INTO fund_transactions (chat_id, rollcall_id, txn_type, amount,"
                    f" description, created_by_uid, created_by_name, created_at, paise)"
                    f" VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph})",
                    (t["chat_id"], t["rollcall_id"], t["txn_type"], t["amount"],
                     t["description"], t["created_by_uid"], t["created_by_name"], now, mark),
                )

            return closure_id
    except Exception:
        logging.exception("write_game_closure_batch failed")
        raise


def get_game_closure(rollcall_id: int) -> Optional[Dict]:
    """Return the closure row for a rollcall, or None if not financially closed."""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"SELECT * FROM game_closures WHERE rollcall_id = {ph}",
                (rollcall_id,),
            )
            row = cursor.fetchone()
            return _closure_row(row)
    except Exception:
        logging.exception("get_game_closure failed")
        raise       # never "nothing": money that can't be read is not zero


def get_nth_game_closure(chat_id: int, n: int = 0) -> Optional[Dict]:
    """Return the Nth most recent closure for a chat (0 = latest, 1 = second most recent).

    Used by /cancel_game_dues ::N to target a specific past game by position.
    """
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"SELECT * FROM game_closures WHERE chat_id = {ph}"
                f" ORDER BY id DESC LIMIT 1 OFFSET {ph}",
                (chat_id, n),
            )
            row = cursor.fetchone()
            return _closure_row(row)
    except Exception:
        logging.exception("get_nth_game_closure failed")
        return None


def get_game_closures(chat_id: int) -> List[Dict]:
    """Every settled game of a chat, oldest first."""
    with _cursor() as cursor:
        ph = "%s" if db_type == "postgresql" else "?"
        cursor.execute(f"SELECT * FROM game_closures WHERE chat_id = {ph} ORDER BY id", (chat_id,))
        return _money_rows(cursor.fetchall(), CLOSURE_MONEY)


def get_latest_game_closure(chat_id: int) -> Optional[Dict]:
    """Return the most recent closure for a chat (for /add_adhoc and defaults)."""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"SELECT * FROM game_closures WHERE chat_id = {ph} ORDER BY id DESC LIMIT 1",
                (chat_id,),
            )
            row = cursor.fetchone()
            return _closure_row(row)
    except Exception:
        logging.exception("get_latest_game_closure failed")
        raise       # never "nothing": money that can't be read is not zero


def get_latest_closure_with_share(chat_id: int, user_id: int) -> Optional[Dict]:
    """The newest settled game this member was charged a share in (where to
    pay their game fee — services.dues.pay_to), or None."""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"""SELECT gc.* FROM game_closures gc
                    WHERE gc.chat_id = {ph}
                      AND EXISTS (SELECT 1 FROM dues_entries d
                                  WHERE d.rollcall_id = gc.rollcall_id
                                    AND d.user_id = {ph} AND d.entry_type = 'share')
                    ORDER BY gc.id DESC LIMIT 1""",
                (chat_id, user_id),
            )
            row = cursor.fetchone()
            return _closure_row(row)
    except Exception:
        logging.exception("get_latest_closure_with_share failed")
        return None


def has_ever_been_collector(chat_id: int, user_id: int) -> bool:
    """True if user_id was the collector on ANY past game closure for this chat.

    No time/count bound by design — once you've collected for this chat,
    you can keep marking payments (mirrors real-world treasurer handoffs
    where the group, not a rotation, decides who's still trusted).
    """
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"SELECT 1 FROM game_closures WHERE chat_id = {ph} AND collector_uid = {ph} LIMIT 1",
                (chat_id, user_id),
            )
            return cursor.fetchone() is not None
    except Exception:
        logging.exception("has_ever_been_collector failed")
        return False


def update_game_closure_collector(
    rollcall_id: int, collector_uid: int, collector_name: str,
    collector_paid_ground: int = None, collector_upi: str = None,
) -> bool:
    """Set/replace the collector on an existing closure (post-close /set_collector).
    Not a money row — game_closures records metadata; ledgers stay append-only."""
    try:
        with _cursor(commit=True) as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            sets = [f"collector_uid = {ph}", f"collector_name = {ph}"]
            params: list = [collector_uid, collector_name]
            if collector_paid_ground is not None:
                sets.append(f"collector_paid_ground = {ph}")
                params.append(collector_paid_ground)
            if collector_upi is not None:
                sets.append(f"collector_upi = {ph}")
                params.append(collector_upi or None)      # "" clears it
            params.append(rollcall_id)
            cursor.execute(
                f"UPDATE game_closures SET {', '.join(sets)} WHERE rollcall_id = {ph}",
                params,
            )
            updated = cursor.rowcount > 0
            return updated
    except Exception as e:
        logging.exception("update_game_closure_collector failed")
        raise databaseError("⚠️ Couldn't update the collector — please try again.") from e


def delete_game_closure(rollcall_id: int) -> bool:
    """Remove a game closure row so the rollcall becomes eligible for re-close.

    game_closures is NOT append-only (metadata, not money rows), so deletion
    is permitted.  The compensating dues_entries and fund_transactions written
    by cancel_game_credit remain for a complete audit trail.
    """
    try:
        with _cursor(commit=True) as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"DELETE FROM game_closures WHERE rollcall_id = {ph}",
                (rollcall_id,),
            )
            deleted = cursor.rowcount > 0
            return deleted
    except Exception as e:
        # The compensating ledger entries have already been written by the
        # time this runs, so swallowing left the ledger saying "reversed"
        # while the closure row still said "closed" — and the game could
        # never be re-closed.
        logging.exception("delete_game_closure failed")
        raise databaseError("⚠️ Couldn't cancel the game's dues — please try again.") from e


def add_dues_entry(
    chat_id: int,
    rollcall_id: int,
    user_id: int,
    member_name: str,
    entry_type: str,
    amount: int,
    memo: str,
    created_by_uid: int,
    created_by_name: str,
) -> int:
    """Append one dues ledger entry. Positive amount = member owes; negative = credit."""
    mark = _paise_mark(chat_id)
    try:
        with _cursor(commit=True) as cur:
            ph = "%s" if db_type == "postgresql" else "?"
            cur.execute(
                f"INSERT INTO dues_entries (chat_id, rollcall_id, user_id, member_name,"
                f" entry_type, amount, memo, created_by_uid, created_by_name, created_at, paise)"
                f" VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph})",
                (chat_id, rollcall_id, user_id, member_name, entry_type, amount, memo,
                 created_by_uid, created_by_name, _dues_now(), mark),
            )
            if db_type == "postgresql":
                cur.execute("SELECT lastval()")
            else:
                cur.execute("SELECT last_insert_rowid()")
            entry_id = cur.fetchone()[0]
        _webhook("dues.posted", chat_id=chat_id, rollcall_id=rollcall_id,
                 data={"entry_id": entry_id, "member": {"user_id": user_id, "name": member_name},
                       "entry_type": entry_type, "amount": amount,
                       "memo": re.sub(r"^payto:[^:]*:[^:]*:[^:]*:", "", memo) if memo else memo,   # dues._PAY_TO
                       # v1 additions: how to read `amount` (money.py) —
                       # smallest unit of this currency.
                       **_currency_fields(chat_id)})
        return entry_id
    except Exception:
        logging.exception("add_dues_entry failed")
        raise


# Member key: entries for real users aggregate on user_id; entries for unowned
# proxies (user_id NULL) aggregate on LOWER(member_name).
_DUES_MEMBER_KEY = "COALESCE(CAST(user_id AS TEXT), LOWER(member_name))"


def _dues_identity_group(chat_id: int, user_id: int = None, member_name: str = None) -> List[tuple]:
    """Every (user_id, member_name) key to query for one dues identity,
    expanded through any active merge (services/identity.py) — canonical +
    every alias. Returns just [that one identity] when unmerged. Lazy
    import: services/identity.py imports db, so db.py can't import it back
    at module level."""
    from services import identity as identity_svc
    group = identity_svc.get_alias_group(chat_id, user_id=user_id, proxy_name=member_name)
    keys = [(group["user_id"], None)] if group["kind"] == "user" else [(None, group["proxy_name"])]
    # Entries are matched in any capitals, so "a" renamed to "A" is one key:
    # as two, every one of its rows was read twice (2026-12-29, ₹115 shown as
    # ₹230 split between the collector and the fund).
    seen = {(name or "").lower() for uid, name in keys if uid is None}
    for alias in group["aliases"]:
        if alias.lower() not in seen:
            seen.add(alias.lower())
            keys.append((None, alias))
    return keys


def _member_display_name(chat_id: int, user_id: int) -> str:
    info = get_member_display_info(chat_id, user_id)
    if info:
        return info.get("first_name") or info.get("username") or str(user_id)
    return str(user_id)


def get_dues_balance(chat_id: int, user_id: int = None, member_name: str = None) -> int:
    """Balance for one member's full alias group (canonical + every merged
    alias, if any). Positive = owes."""
    try:
        ph = "%s" if db_type == "postgresql" else "?"
        total = 0
        for uid, mname in _dues_identity_group(chat_id, user_id=user_id, member_name=member_name):
            with _cursor() as cursor:
                if uid is not None:
                    cursor.execute(
                        f"SELECT COALESCE(SUM({_AMOUNT}), 0) FROM dues_entries"
                        f" WHERE chat_id = {ph} AND user_id = {ph}",
                        (chat_id, uid),
                    )
                else:
                    cursor.execute(
                        f"SELECT COALESCE(SUM({_AMOUNT}), 0) FROM dues_entries"
                        f" WHERE chat_id = {ph} AND user_id IS NULL AND LOWER(member_name) = {ph}",
                        (chat_id, (mname or "").lower()),
                    )
                row = cursor.fetchone()
                total += int(row[0] or 0)
        return total
    except Exception:
        logging.exception("get_dues_balance failed")
        raise       # never "nothing": money that can't be read is not zero


def get_all_dues_balances(chat_id: int, nonzero_only: bool = False) -> List[Dict]:
    """Per-member balances for a chat, combined across any merged identity
    aliases. Each row: user_id, member_name (canonical display name), balance.

    Groups on the raw per-identity key first (as before), then folds rows
    sharing a canonical identity in Python — mirrors get_leaderboard_by_
    attendance's existing two-step SQL-then-Python-merge precedent.
    nonzero_only is applied AFTER the fold, not via SQL HAVING, since two
    aliases whose raw balances net to zero must not survive as two
    separate nonzero-looking rows.
    """
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"SELECT MAX(user_id) AS user_id, MAX(member_name) AS member_name,"
                f" SUM({_AMOUNT}) AS balance"
                f" FROM dues_entries WHERE chat_id = {ph}"
                f" GROUP BY {_DUES_MEMBER_KEY}",
                (chat_id,),
            )
            raw_rows = [dict(r) for r in cursor.fetchall()]

        from services import identity as identity_svc
        # Batch-fetched once instead of one get_identity_link query per
        # proxy row below — see get_canonical_map.
        canonical_map = identity_svc.get_canonical_map(chat_id)
        merged: Dict[tuple, Dict] = {}
        for row in raw_rows:
            uid = row.get("user_id")
            mname = row.get("member_name")
            canonical = (identity_svc.resolve_canonical(chat_id, user_id=uid) if uid is not None
                         else canonical_map.get((mname or "").lower(),
                                                 {"kind": "proxy", "user_id": None, "proxy_name": mname}))
            if canonical["kind"] == "user":
                key = ("user", canonical["user_id"])
            else:
                key = ("proxy", (canonical["proxy_name"] or "").lower())
            existing = merged.get(key)
            if existing is None:
                existing = merged[key] = {
                    "user_id": canonical["user_id"], "member_name": None,
                    "balance": 0,
                }
                if canonical["kind"] == "proxy" and (mname or "").lower() in canonical_map:
                    existing["_lead"] = canonical["proxy_name"]
            existing["balance"] = (existing["balance"] or 0) + (row.get("balance") or 0)
            # Prefer the canonical identity's OWN raw row's stored
            # member_name over an alias's — a real user's actual ledger
            # name (or a canonical proxy's own name) beats a synthesized
            # fallback, which only kicks in below if the canonical never
            # had its own dues_entries row (it only appears here because
            # an alias points at it).
            is_canonical_own_row = (
                (canonical["kind"] == "user" and uid == canonical["user_id"])
                or (canonical["kind"] == "proxy" and uid is None
                    and (mname or "").lower() == (canonical["proxy_name"] or "").lower())
            )
            if mname and (existing["member_name"] is None or is_canonical_own_row):
                existing["member_name"] = mname

        result = list(merged.values())
        # Renamed people (services/rename): the ledger keeps the name each
        # entry was written under, lists show the one they have now.
        renamed = get_renamed_members(chat_id)
        for (kind, _), row in merged.items():
            if kind == "user" and row["user_id"] in renamed:
                row["member_name"] = renamed[row["user_id"]][0]
            elif kind == "proxy":
                row["member_name"] = row.pop("_lead", None) or row["member_name"]
        for row in result:
            if not row["member_name"]:
                row["member_name"] = _member_display_name(chat_id, row["user_id"])
        # "label": what lists show — two people with one name told apart
        # (utils.names). member_name stays the name entries are keyed by.
        from utils.names import person_label
        for row in result:
            row["label"] = person_label(chat_id, row["user_id"], row["member_name"])
        if nonzero_only:
            result = [r for r in result if (r["balance"] or 0) != 0]
        result.sort(key=lambda r: r["balance"] or 0, reverse=True)
        return result
    except Exception:
        logging.exception("get_all_dues_balances failed")
        raise       # never "nothing": money that can't be read is not zero


def get_dues_entries(
    chat_id: int, user_id: int = None, member_name: str = None,
    limit: int = 15, offset: int = 0,
) -> List[Dict]:
    """Paginated ledger lines, newest first. When a member key is given,
    combines the full alias group (canonical + every merged alias) into
    one interleaved, correctly-paginated ledger."""
    try:
        ph = "%s" if db_type == "postgresql" else "?"
        if user_id is None and member_name is None:
            with _cursor() as cursor:
                cursor.execute(
                    f"SELECT * FROM dues_entries WHERE chat_id = {ph}"
                    f" ORDER BY id DESC LIMIT {ph} OFFSET {ph}",
                    (chat_id, limit, offset),
                )
                return _money_rows(cursor.fetchall())

        rows = []
        for uid, mname in _dues_identity_group(chat_id, user_id=user_id, member_name=member_name):
            with _cursor() as cursor:
                if uid is not None:
                    cursor.execute(
                        f"SELECT * FROM dues_entries WHERE chat_id = {ph} AND user_id = {ph}"
                        f" ORDER BY id DESC",
                        (chat_id, uid),
                    )
                else:
                    cursor.execute(
                        f"SELECT * FROM dues_entries WHERE chat_id = {ph} AND user_id IS NULL"
                        f" AND LOWER(member_name) = {ph} ORDER BY id DESC",
                        (chat_id, (mname or "").lower()),
                    )
                rows.extend(dict(r) for r in cursor.fetchall())
        rows.sort(key=lambda r: r["id"], reverse=True)
        return _money_rows(rows[offset:offset + limit])
    except Exception:
        logging.exception("get_dues_entries failed")
        raise       # never "nothing": money that can't be read is not zero


def get_dues_entries_for_rollcall(rollcall_id: int) -> List[Dict]:
    """All ledger lines attached to one game (for cancel-credit reversal)."""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"SELECT * FROM dues_entries WHERE rollcall_id = {ph} ORDER BY id ASC",
                (rollcall_id,),
            )
            return _money_rows(cursor.fetchall())
    except Exception:
        logging.exception("get_dues_entries_for_rollcall failed")
        raise       # never "nothing": money that can't be read is not zero


def get_proxy_owner_uid(chat_id: int, member_name: str) -> Optional[int]:
    """Return the Telegram user_id of the proxy owner for member_name, if recorded.

    Looks at the most recent dues_entry for member_name whose memo matches the
    format "owner:{uid}:{name}" written by close_game for owned proxies.
    Returns None for unowned proxies or if the memo format is older.
    """
    import re as _re
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"SELECT memo FROM dues_entries WHERE chat_id = {ph}"
                f" AND LOWER(member_name) = LOWER({ph})"
                # A bare % in the text breaks psycopg2's own placeholders.
                f" AND memo LIKE {ph}"
                f" ORDER BY id DESC LIMIT 1",
                (chat_id, member_name, "owner:%"),
            )
            row = cursor.fetchone()
            if not row:
                return None
            m = _re.match(r"owner:(\d+):", dict(row)["memo"])
            return int(m.group(1)) if m else None
    except Exception:
        logging.exception("get_proxy_owner_uid failed")
        return None


def count_dues_entries(chat_id: int) -> int:
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(f"SELECT COUNT(*) FROM dues_entries WHERE chat_id = {ph}", (chat_id,))
            row = cursor.fetchone()
            return row[0] if row else 0
    except Exception:
        logging.exception("count_dues_entries failed")
        return 0


def add_fund_transaction(
    chat_id: int,
    rollcall_id: int,
    txn_type: str,
    amount: int,
    description: str,
    created_by_uid: int,
    created_by_name: str,
) -> int:
    """Append one fund ledger entry. Positive = into fund; negative = out."""
    mark = _paise_mark(chat_id)
    try:
        with _cursor(commit=True) as cur:
            ph = "%s" if db_type == "postgresql" else "?"
            cur.execute(
                f"INSERT INTO fund_transactions (chat_id, rollcall_id, txn_type, amount,"
                f" description, created_by_uid, created_by_name, created_at, paise)"
                f" VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph})",
                (chat_id, rollcall_id, txn_type, amount, description,
                 created_by_uid, created_by_name, _dues_now(), mark),
            )
            if db_type == "postgresql":
                cur.execute("SELECT lastval()")
            else:
                cur.execute("SELECT last_insert_rowid()")
            return cur.fetchone()[0]
    except Exception:
        logging.exception("add_fund_transaction failed")
        raise


def get_fund_balance(chat_id: int) -> int:
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"SELECT COALESCE(SUM({_AMOUNT}), 0) FROM fund_transactions WHERE chat_id = {ph}",
                (chat_id,),
            )
            row = cursor.fetchone()
            return int(row[0] or 0)
    except Exception:
        logging.exception("get_fund_balance failed")
        raise       # never "nothing": money that can't be read is not zero


def get_fund_transactions(chat_id: int, limit: int = 15, offset: int = 0) -> List[Dict]:
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"SELECT * FROM fund_transactions WHERE chat_id = {ph}"
                f" ORDER BY id DESC LIMIT {ph} OFFSET {ph}",
                (chat_id, limit, offset),
            )
            return _money_rows(cursor.fetchall())
    except Exception:
        logging.exception("get_fund_transactions failed")
        raise       # never "nothing": money that can't be read is not zero


def get_fund_transactions_for_rollcall(rollcall_id: int) -> List[Dict]:
    """All fund transactions attached to one rollcall (for cancellation reversal)."""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"SELECT * FROM fund_transactions WHERE rollcall_id = {ph} ORDER BY id ASC",
                (rollcall_id,),
            )
            return _money_rows(cursor.fetchall())
    except Exception:
        logging.exception("get_fund_transactions_for_rollcall failed")
        raise       # never "nothing": money that can't be read is not zero


def count_fund_transactions(chat_id: int) -> int:
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(f"SELECT COUNT(*) FROM fund_transactions WHERE chat_id = {ph}", (chat_id,))
            row = cursor.fetchone()
            return row[0] if row else 0
    except Exception:
        logging.exception("count_fund_transactions failed")
        raise       # never "nothing": money that can't be read is not zero


def get_latest_closeable_rollcall(chat_id: int) -> Optional[Dict]:
    """Most recent ended, not-cancelled rollcall with no financial closure yet
    (dues-epoch filtered — see _dues_epoch_clause)."""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            active_false = "FALSE" if db_type == "postgresql" else "0"
            epoch_sql, epoch_params = _dues_epoch_clause(chat_id, ph)
            cursor.execute(
                f"""SELECT r.* FROM rollcalls r
                    LEFT JOIN game_closures gc ON gc.rollcall_id = r.id
                    WHERE r.chat_id = {ph}
                      AND r.is_active = {active_false}
                      AND COALESCE(r.is_cancelled, {active_false}) = {active_false}
                      AND gc.id IS NULL{epoch_sql}
                    ORDER BY r.ended_at IS NULL ASC, r.ended_at DESC, r.id DESC LIMIT 1""",
                (chat_id, *epoch_params),
            )
            row = cursor.fetchone()
            return dict(row) if row else None
    except Exception:
        logging.exception("get_latest_closeable_rollcall failed")
        return None


def freeze_group_upi(chat_id: int, old: Optional[str]) -> int:
    """The group's payment address is changing: games already settled on `old`
    keep it (old None: they all follow the group again). Returns how many."""
    ph = "%s" if db_type == "postgresql" else "?"
    with _cursor(commit=True) as cur:
        if old is None:
            cur.execute(f"UPDATE game_closures SET group_upi = NULL WHERE chat_id = {ph}"
                        " AND group_upi IS NOT NULL", (chat_id,))
        else:
            cur.execute(f"UPDATE game_closures SET group_upi = {ph} WHERE chat_id = {ph}"
                        " AND group_upi IS NULL AND COALESCE(collector_upi, '') = ''", (old, chat_id))
        return max(cur.rowcount, 0)


def get_last_collector_upi(chat_id: int, user_id: int) -> Optional[str]:
    """The UPI this member used the last time they collected, or None.
    Source of the collector-UPI memory: most recent closure wins, so
    correcting the UPI once self-heals every future suggestion."""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"""SELECT collector_upi FROM game_closures
                    WHERE chat_id = {ph} AND collector_uid = {ph}
                      AND collector_upi IS NOT NULL
                    ORDER BY id DESC LIMIT 1""",
                (chat_id, user_id),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return row["collector_upi"] if isinstance(row, dict) else row[0]
    except Exception:
        logging.exception("get_last_collector_upi failed")
        return None


# ── penalty_tiers ─────────────────────────────────────────────────────────────

def upsert_penalty_tier(
    chat_id: int,
    name: str,
    amount: int,
    description: Optional[str] = None,
    late_minutes_threshold: Optional[int] = None,
    is_ditch: bool = False,
) -> bool:
    """Insert or replace a penalty tier for a chat. name is unique per chat.

    If is_ditch=True, clears the is_ditch flag from all other tiers for this
    chat first (only one ditch tier per group).
    """
    mark = _paise_mark(chat_id)
    try:
        with _cursor(commit=True) as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            now = _utcnow_naive().isoformat()
            clean_name = name.strip().lower()
            ditch_int = 1 if is_ditch else 0

            if is_ditch:
                cursor.execute(
                    f"UPDATE penalty_tiers SET is_ditch = 0 WHERE chat_id = {ph} AND name != {ph}",
                    (chat_id, clean_name),
                )

            if db_type == "postgresql":
                cursor.execute(
                    f"INSERT INTO penalty_tiers"
                    f" (chat_id, name, amount, description, late_minutes_threshold, is_ditch, created_at, paise)"
                    f" VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph})"
                    f" ON CONFLICT (chat_id, name) DO UPDATE SET"
                    f"  amount=EXCLUDED.amount,"
                    f"  paise=EXCLUDED.paise,"
                    f"  description=EXCLUDED.description,"
                    f"  late_minutes_threshold=EXCLUDED.late_minutes_threshold,"
                    f"  is_ditch=EXCLUDED.is_ditch",
                    (chat_id, clean_name, amount, description,
                     late_minutes_threshold, ditch_int, now, mark),
                )
            else:
                cursor.execute(
                    f"INSERT OR REPLACE INTO penalty_tiers"
                    f" (chat_id, name, amount, description, late_minutes_threshold, is_ditch, created_at, paise)"
                    f" VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph})",
                    (chat_id, clean_name, amount, description,
                     late_minutes_threshold, ditch_int, now, mark),
                )
            return True
    except Exception as e:
        logging.exception("upsert_penalty_tier failed")
        raise databaseError("⚠️ Couldn't save that penalty tier — please try again.") from e


def _dues_epoch_clause(chat_id: int, ph: str):
    """(sql_fragment, params) restricting closeable-game queries to games ended
    after the chat's dues epoch. The epoch is stamped when dues is (re-)enabled
    or a season reset runs — games from before it (pre-dues history, or games
    played while dues was disabled) must never surface as 'unsettled', or an
    admin could retroactively charge members for games settled outside the
    system. NULL epoch (legacy groups) = no restriction."""
    epoch = (get_or_create_chat(chat_id) or {}).get("dues_epoch")
    if not epoch:
        return "", ()
    # >=, not >: a game ending in the very second a season starts (dues just
    # switched on, or /new_season) belongs to it — it was never part of the
    # balances a reset cleared. Strict > made such a game unsettleable.
    return f" AND r.ended_at >= {ph}", (epoch,)


def rollcall_predates_dues_epoch(chat_id: int, rollcall_id: int) -> bool:
    """True when this game falls outside the chat's current dues epoch — the
    exact complement of _dues_epoch_clause, so "can be re-settled" and "can
    be cancelled" can never disagree. NULL epoch (legacy) → False."""
    ph = "%s" if db_type == "postgresql" else "?"
    epoch_sql, epoch_params = _dues_epoch_clause(chat_id, ph)
    if not epoch_sql:
        return False
    with _cursor() as cursor:
        cursor.execute(
            f"SELECT 1 FROM rollcalls r WHERE r.id = {ph}{epoch_sql}",
            (rollcall_id, *epoch_params),
        )
        return cursor.fetchone() is None


def get_unsettled_rollcalls(chat_id: int, limit: int = 10) -> List[Dict]:
    """All ended, not-cancelled rollcalls with no financial closure yet and
    ended after the dues epoch, newest first. Same query as
    get_latest_closeable_rollcall minus the LIMIT 1 — used by /settle_dues so
    an admin can reach an older unsettled game, not just the latest one."""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            active_false = "FALSE" if db_type == "postgresql" else "0"
            epoch_sql, epoch_params = _dues_epoch_clause(chat_id, ph)
            cursor.execute(
                f"""SELECT r.* FROM rollcalls r
                    LEFT JOIN game_closures gc ON gc.rollcall_id = r.id
                    WHERE r.chat_id = {ph}
                      AND r.is_active = {active_false}
                      AND COALESCE(r.is_cancelled, {active_false}) = {active_false}
                      AND gc.id IS NULL{epoch_sql}
                    ORDER BY r.ended_at IS NULL ASC, r.ended_at DESC, r.id DESC LIMIT {ph}""",
                (chat_id, *epoch_params, limit),
            )
            rows = cursor.fetchall()
            return [dict(row) for row in rows]
    except Exception:
        logging.exception("get_unsettled_rollcalls failed")
        return []


def get_penalty_tiers(chat_id: int) -> List[Dict]:
    """Return all penalty tiers for a chat, ordered by amount ascending."""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"SELECT * FROM penalty_tiers WHERE chat_id = {ph} ORDER BY amount ASC",
                (chat_id,),
            )
            return sorted(_money_rows(cursor.fetchall()), key=lambda t: t["amount"])
    except Exception:
        logging.exception("get_penalty_tiers failed")
        return []


def get_penalty_tier(chat_id: int, name: str) -> Optional[Dict]:
    """Return a single penalty tier by name (case-insensitive)."""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"SELECT * FROM penalty_tiers WHERE chat_id = {ph} AND name = {ph}",
                (chat_id, name.strip().lower()),
            )
            row = cursor.fetchone()
            return _money_rows([row])[0] if row else None
    except Exception:
        logging.exception("get_penalty_tier failed")
        return None


def get_tier_for_minutes(chat_id: int, minutes: int) -> Optional[Dict]:
    """Find the best matching late tier for a given number of minutes late.

    Returns the tier with the highest late_minutes_threshold that is still
    <= minutes.  Returns None when no configured tier covers this duration.
    """
    tiers = get_penalty_tiers(chat_id)
    candidates = [
        t for t in tiers
        if t.get("late_minutes_threshold") is not None
        and t["late_minutes_threshold"] <= minutes
    ]
    return max(candidates, key=lambda t: t["late_minutes_threshold"]) if candidates else None


def get_ditch_tier(chat_id: int) -> Optional[Dict]:
    """Return the tier flagged as is_ditch=1 for this chat, or None."""
    for t in get_penalty_tiers(chat_id):
        if t.get("is_ditch"):
            return t
    return None


def delete_penalty_tier(chat_id: int, name: str) -> bool:
    """Delete a penalty tier by name. Returns True if a row was deleted."""
    try:
        with _cursor(commit=True) as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"DELETE FROM penalty_tiers WHERE chat_id = {ph} AND name = {ph}",
                (chat_id, name.strip().lower()),
            )
            deleted = cursor.rowcount > 0
            return deleted
    except Exception:
        logging.exception("delete_penalty_tier failed")
        return False


# ── web_direct_login_tokens helpers ──────────────────────────────────────────

def create_web_direct_login_token(
    token: str,
    chat_id: int,
    tg_user_id: int,
    tg_name: str,
    created_by_uid: int,
    created_by_name: str,
    expires_at: "datetime",
) -> None:
    """Store a single-use admin-issued web login token."""
    try:
        with _cursor(commit=True) as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            cursor.execute(
                f"INSERT INTO web_direct_login_tokens "
                f"(token, chat_id, tg_user_id, tg_name, created_by_uid, created_by_name, expires_at) "
                f"VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph})",
                (token, chat_id, tg_user_id, tg_name, created_by_uid, created_by_name, expires_at.isoformat()),
            )
    except Exception:
        logging.exception("create_web_direct_login_token failed")
        raise


def consume_web_direct_login_token(token: str) -> Optional[Dict]:
    """Atomically mark the token as used and return its payload, or None if invalid/expired/used."""
    conn = get_connection()
    cursor = None
    try:
        cursor = conn.cursor()
        ph = '%s' if db_type == 'postgresql' else '?'
        now = _utcnow_naive().isoformat()
        cursor.execute(
            f"UPDATE web_direct_login_tokens SET used_at={ph} "
            f"WHERE token={ph} AND used_at IS NULL AND expires_at > {ph}",
            (now, token, now),
        )
        if cursor.rowcount == 0:
            conn.commit()
            return None
        conn.commit()
        cursor.execute(
            f"SELECT chat_id, tg_user_id, tg_name FROM web_direct_login_tokens WHERE token={ph}",
            (token,),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        if isinstance(row, dict):
            return dict(row)
        return {'chat_id': row[0], 'tg_user_id': row[1], 'tg_name': row[2]}
    except Exception:
        conn.rollback()
        logging.exception("consume_web_direct_login_token failed")
        return None
    finally:
        if cursor is not None:
            cursor.close()
        if db_type == 'postgresql':
            release_connection(conn)


def peek_web_direct_login_token(token: str) -> Optional[Dict]:
    """Read-only lookup of a still-valid (unused, unexpired) weblogin token —
    does NOT consume it. Used by the GET /auth/weblogin/{token} redirect
    handler to resolve which group to redirect to, without spending the
    token before the frontend has had a chance to POST-redeem it for the
    actual identity token (see consume_web_direct_login_token, which does
    the real one-time consumption at that later step)."""
    try:
        with _cursor() as cursor:
            ph = '%s' if db_type == 'postgresql' else '?'
            now = _utcnow_naive().isoformat()
            cursor.execute(
                f"SELECT chat_id, tg_user_id, tg_name FROM web_direct_login_tokens "
                f"WHERE token={ph} AND used_at IS NULL AND expires_at > {ph}",
                (token, now),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return dict(row)
    except Exception:
        logging.exception("peek_web_direct_login_token failed")
        return None


# ── Digest / periodic-job helpers ─────────────────────────────────────────────

def get_latest_ended_rollcall(chat_id: int) -> Optional[Dict]:
    """Most recent ended, not-cancelled rollcall — full row (for /repeat)."""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            active_false = "FALSE" if db_type == "postgresql" else "0"
            cursor.execute(
                f"""SELECT * FROM rollcalls
                    WHERE chat_id = {ph}
                      AND is_active = {active_false}
                      AND COALESCE(is_cancelled, {active_false}) = {active_false}
                    ORDER BY ended_at IS NULL ASC, ended_at DESC, id DESC LIMIT 1""",
                (chat_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None
    except Exception:
        logging.exception("get_latest_ended_rollcall failed")
        return None


def _currency_fields(chat_id) -> Dict:
    try:
        import money
        m = money.meta(chat_id)
        return {"currency": m["code"], "currency_decimals": m["decimals"]}
    except Exception:
        return {"currency": "INR", "currency_decimals": 0}


# ── Late arrivals (services/late_arrivals.py) ────────────────────────────────

def set_late_arrival(chat_id: int, rollcall_id: int, who_key: str, user_id, proxy_name,
                     marked_by: int) -> None:
    """Record one player as late for one game (idempotent)."""
    with _cursor(commit=True) as cursor:
        p = ph()
        conflict = "ON CONFLICT (rollcall_id, who_key) DO NOTHING"
        cursor.execute(
            f"INSERT INTO late_arrivals (rollcall_id, chat_id, who_key, user_id, proxy_name, marked_by) "
            f"VALUES ({p}, {p}, {p}, {p}, {p}, {p}) {conflict}",
            (rollcall_id, chat_id, who_key, user_id, proxy_name, marked_by))


def clear_late_arrival(rollcall_id: int, who_key: str) -> None:
    with _cursor(commit=True) as cursor:
        cursor.execute(f"DELETE FROM late_arrivals WHERE rollcall_id = {ph()} AND who_key = {ph()}",
                       (rollcall_id, who_key))


def get_late_arrivals(rollcall_id: int) -> List[Dict]:
    """[{who_key, user_id, proxy_name}] marked late for this game."""
    try:
        with _cursor() as cursor:
            cursor.execute(f"SELECT who_key, user_id, proxy_name FROM late_arrivals "
                           f"WHERE rollcall_id = {ph()} ORDER BY id", (rollcall_id,))
            return [dict(r) for r in cursor.fetchall()]
    except Exception:
        logging.exception("get_late_arrivals failed")
        return []


def count_late_arrivals(chat_id: int, user_ids=(), proxy_names=()) -> int:
    """Completed games a person (all their names) was marked late for —
    each game once, like every per-person count."""
    user_ids = [u for u in user_ids if isinstance(u, int)]
    proxy_names = [n for n in proxy_names if n]
    if not user_ids and not proxy_names:
        return 0
    try:
        with _cursor() as cursor:
            p = ph()
            conds, params = [], [chat_id]
            if user_ids:
                conds.append(f"la.user_id IN ({','.join([p] * len(user_ids))})")
                params += user_ids
            if proxy_names:
                conds.append(f"LOWER(la.proxy_name) IN ({','.join([f'LOWER({p})'] * len(proxy_names))})")
                params += proxy_names
            cursor.execute(
                f"SELECT COUNT(DISTINCT la.rollcall_id) FROM late_arrivals la "
                f"JOIN rollcalls r ON r.id = la.rollcall_id "
                f"WHERE la.chat_id = {p} AND {_completed_sql('r')} AND ({' OR '.join(conds)})",
                params)
            row = cursor.fetchone()
            return int((list(row.values())[0] if isinstance(row, dict) else row[0]) or 0)
    except Exception:
        logging.exception("count_late_arrivals failed")
        return 0


def get_late_arrival_counts_by_game(chat_id: int) -> Dict[int, int]:
    try:
        with _cursor() as cursor:
            cursor.execute(f"SELECT rollcall_id, COUNT(*) FROM late_arrivals WHERE chat_id = {ph()} "
                           f"GROUP BY rollcall_id", (chat_id,))
            return {int((list(r.values()) if isinstance(r, dict) else r)[0]):
                    int((list(r.values()) if isinstance(r, dict) else r)[1]) for r in cursor.fetchall()}
    except Exception:
        logging.exception("get_late_arrival_counts_by_game failed")
        return {}


def get_late_arrivals_recorded_since():
    try:
        with _cursor() as cursor:
            cursor.execute("SELECT MIN(marked_at) FROM late_arrivals")
            row = cursor.fetchone()
            return (list(row.values())[0] if isinstance(row, dict) else row[0]) if row else None
    except Exception:
        logging.exception("get_late_arrivals_recorded_since failed")
        return None


def chat_has_money(chat_id: int) -> bool:
    """Whether a group has any money on record (dues ledger or fund) — once
    it does, its currency can't change: stored amounts would be re-read at
    another currency's scale (money.py)."""
    try:
        with _cursor() as cursor:
            p = ph()
            for table in ("dues_entries", "fund_transactions"):
                cursor.execute(f"SELECT 1 FROM {table} WHERE chat_id = {p} LIMIT 1", (chat_id,))
                if cursor.fetchone():
                    return True
            return False
    except Exception:
        logging.exception("chat_has_money failed")
        return True          # unsure → refuse the change


def get_completed_games(chat_id: int) -> List[Dict]:
    """Every completed game of a chat (ended, not cancelled), by id:
    id, title, finalize_date, created_at, ended_at, timezone. The reviews
    (services/review.py) file each game by the day it was played."""
    try:
        with _cursor() as cursor:
            p = ph()
            cursor.execute(
                f"SELECT r.id, r.title, r.finalize_date, r.created_at, r.ended_at, r.timezone "
                f"FROM rollcalls r WHERE r.chat_id = {p} "
                f"AND {_completed_sql('r')} ORDER BY r.id", (chat_id,))
            return [dict(row) for row in cursor.fetchall()]
    except Exception:
        logging.exception("get_completed_games failed")
        return []


def get_completed_game_rows(chat_id: int) -> List[Dict]:
    """Every member and guest row on this chat's completed games:
    {rollcall_id, user_id (None for a guest), name (guest name), status,
    played (the one 'played' rule: IN and not marked absent), first_name,
    username (a member's, as on that game)}."""
    try:
        with _cursor() as cursor:
            p = ph()
            cursor.execute(
                f"SELECT u.rollcall_id, u.user_id, NULL, u.status, "
                f"CASE WHEN {_user_played_sql('u', 'r')} THEN 1 ELSE 0 END, u.first_name, u.username "
                f"FROM users u JOIN rollcalls r ON r.id = u.rollcall_id "
                f"WHERE r.chat_id = {p} AND {_completed_sql('r')} "
                f"AND u.user_id IS NOT NULL "
                f"UNION ALL "
                f"SELECT pu.rollcall_id, NULL, pu.name, pu.status, "
                f"CASE WHEN {_proxy_played_sql('pu', 'r')} THEN 1 ELSE 0 END, NULL, NULL "
                f"FROM proxy_users pu JOIN rollcalls r ON r.id = pu.rollcall_id "
                f"WHERE r.chat_id = {p} AND {_completed_sql('r')} "
                f"AND pu.name IS NOT NULL",
                (chat_id, chat_id))
            out = []
            for row in cursor.fetchall():
                rid, uid, name, status, played, first, uname = (
                    list(row.values()) if isinstance(row, dict) else list(row))[:7]
                out.append({"rollcall_id": rid, "user_id": uid, "name": name,
                            "status": status, "played": bool(played),
                            "first_name": first, "username": uname})
            return out
    except Exception:
        logging.exception("get_completed_game_rows failed")
        return []


def get_late_drop_counts_by_game(chat_id: int) -> Dict[int, int]:
    """{rollcall_id: late drop-outs who did not end IN or waiting} — the
    same rule as get_fill_history's late_drops."""
    try:
        with _cursor() as cursor:
            p = ph()
            cursor.execute(
                f"SELECT ld.rollcall_id, COUNT(*) FROM late_drops ld "
                f"JOIN rollcalls r ON r.id = ld.rollcall_id WHERE r.chat_id = {p} "
                f"AND NOT EXISTS (SELECT 1 FROM users u WHERE u.rollcall_id = ld.rollcall_id "
                f"AND u.user_id = ld.user_id AND u.status IN ('in', 'waitlist')) "
                f"GROUP BY ld.rollcall_id", (chat_id,))
            return {int((list(r.values()) if isinstance(r, dict) else r)[0]):
                    int((list(r.values()) if isinstance(r, dict) else r)[1]) for r in cursor.fetchall()}
    except Exception:
        logging.exception("get_late_drop_counts_by_game failed")
        return {}


def get_late_drops_recorded_since():
    """When the bot started recording late drops (its first row, any group),
    or None if it never has."""
    try:
        with _cursor() as cursor:
            cursor.execute("SELECT MIN(dropped_at) FROM late_drops")
            row = cursor.fetchone()
            return (list(row.values())[0] if isinstance(row, dict) else row[0]) if row else None
    except Exception:
        logging.exception("get_late_drops_recorded_since failed")
        return None


def get_fill_history(chat_id: int, since_utc: Optional[str] = None) -> List[Dict]:
    """Every completed (ended, not cancelled) rollcall since since_utc (all
    time when None), with what is needed to tell whether it filled:

      title, in_list_limit, created_at (opened), finalize_date / ended_at
      signups     — IN or waitlisted at close, members and guests
      late_drops  — late drop-outs who didn't end IN/waitlisted (they held
                    a spot once; the vote rows alone no longer show it)
      join_times  — first-vote time of each signup, oldest first

    No vote history is kept, so someone who dropped well before the game
    and was not replaced is invisible here — "filled" can only under-count."""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            no = "FALSE" if db_type == "postgresql" else "0"
            done = (f"r.chat_id = {ph} AND r.is_active = {no} AND r.ended_at IS NOT NULL "
                    f"AND COALESCE(r.is_cancelled, {no}) = {no}")
            params: tuple = (chat_id,)
            if since_utc:
                done += f" AND r.ended_at >= {ph}"
                params += (since_utc,)
            cursor.execute(
                f"SELECT r.id, r.title, r.finalize_date, r.created_at, r.ended_at, r.in_list_limit "
                f"FROM rollcalls r WHERE {done} ORDER BY r.ended_at", params)
            games = {row["id"]: dict(row, signups=0, late_drops=0, join_times=[])
                     for row in (dict(x) for x in cursor.fetchall())}
            if not games:
                return []
            cursor.execute(
                f"SELECT u.rollcall_id, u.created_at FROM users u JOIN rollcalls r ON r.id = u.rollcall_id "
                f"WHERE {done} AND u.status IN ('in', 'waitlist') "
                f"UNION ALL "
                f"SELECT p.rollcall_id, p.created_at FROM proxy_users p JOIN rollcalls r ON r.id = p.rollcall_id "
                f"WHERE {done} AND p.status IN ('in', 'waitlist')", params + params)
            for row in cursor.fetchall():
                g = games.get(row[0])
                if g is not None:
                    g["signups"] += 1
                    g["join_times"].append(row[1])
            cursor.execute(
                f"SELECT ld.rollcall_id, COUNT(*) FROM late_drops ld JOIN rollcalls r ON r.id = ld.rollcall_id "
                f"WHERE {done} AND NOT EXISTS (SELECT 1 FROM users u WHERE u.rollcall_id = ld.rollcall_id "
                f"AND u.user_id = ld.user_id AND u.status IN ('in', 'waitlist')) "
                f"GROUP BY ld.rollcall_id", params)
            for row in cursor.fetchall():
                if row[0] in games:
                    games[row[0]]["late_drops"] = int(row[1])
            for g in games.values():
                g["join_times"].sort(key=str)
            return list(games.values())
    except Exception:
        logging.exception("get_fill_history failed")
        return []


def get_fund_transactions_between(chat_id: int, start_utc: str, end_utc: str) -> List[Dict]:
    """Fund transactions in a UTC window (for the monthly statement).

    Ledger created_at is TEXT in _dues_now()'s "YYYY-MM-DDTHH:MM:SSZ" form and
    compares as text, so the bounds are rewritten to that same form first —
    a "YYYY-MM-DD HH:MM:SS" bound sorts every 'T' row of its boundary day
    after it (' ' < 'T'), dropping a non-UTC chat's month-edge rows into the
    wrong statement."""
    start_utc, end_utc = _as_ledger_ts(start_utc), _as_ledger_ts(end_utc)
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"""SELECT * FROM fund_transactions
                    WHERE chat_id = {ph} AND created_at >= {ph} AND created_at < {ph}
                    ORDER BY created_at, id""",
                (chat_id, start_utc, end_utc),
            )
            return _money_rows(cursor.fetchall())
    except Exception:
        logging.exception("get_fund_transactions_between failed")
        raise       # never "nothing": money that can't be read is not zero


def get_idle_chats(cutoff_utc: str) -> List[Dict]:
    """Chats with at least one template whose most recent rollcall predates cutoff.

    Returns [{'chat_id', 'last_rc_at', 'last_idle_nudge', 'group_name'}].
    Only group chats (negative ids) — private chats can't hold rollcall games.
    """
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"""SELECT c.chat_id, c.group_name, c.last_idle_nudge,
                           MAX(r.created_at) AS last_rc_at
                    FROM chats c
                    JOIN rollcalls r ON r.chat_id = c.chat_id
                    WHERE c.chat_id < 0
                      AND EXISTS (SELECT 1 FROM templates t WHERE t.chatid = c.chat_id)
                    GROUP BY c.chat_id, c.group_name, c.last_idle_nudge
                    HAVING MAX(r.created_at) < {ph}""",
                (cutoff_utc,),
            )
            return [dict(row) for row in cursor.fetchall()]
    except Exception:
        logging.exception("get_idle_chats failed")
        return []


def get_last_admin_actor(chat_id: int) -> Optional[Dict]:
    """Most recent admin actor for a chat from the audit log — {'admin_id', 'admin_name'}."""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"""SELECT admin_id, admin_name FROM admin_actions
                    WHERE chat_id = {ph} AND action_type NOT IN ('vote', 'teams') ORDER BY id DESC LIMIT 1""",
                (chat_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None
    except Exception:
        logging.exception("get_last_admin_actor failed")
        return None


# ── The dues record (services/dues_record) ────────────────────────────────────
# These raise instead of answering "nothing": an empty record would look like a
# group without dues.

def get_dues_chat_ids() -> List[int]:
    """Every group with dues switched on."""
    on = "TRUE" if db_type == "postgresql" else "1"
    with _cursor() as cursor:
        cursor.execute(f"SELECT chat_id FROM chats WHERE dues_enabled = {on}")
        return [r[0] for r in cursor.fetchall()]


def money_counts() -> Dict[int, tuple]:
    """{chat_id: (dues entries, fund entries)}; rows are only ever added."""
    counts: Dict[int, list] = {}
    with _cursor() as cursor:
        for i, table in enumerate(("dues_entries", "fund_transactions")):
            cursor.execute(f"SELECT chat_id, COUNT(*) FROM {table} GROUP BY chat_id")
            for r in cursor.fetchall():
                counts.setdefault(r[0], [0, 0])[i] = r[1]
    return {c: tuple(n) for c, n in counts.items()}


def get_all_money_rows(chat_id: int) -> tuple:
    """(dues entries, fund transactions) of a group, oldest first."""
    out = []
    with _cursor() as cursor:
        for table in ("dues_entries", "fund_transactions"):
            cursor.execute(f"SELECT * FROM {table} WHERE chat_id = {ph()} ORDER BY id", (chat_id,))
            out.append(_money_rows(cursor.fetchall()))
    return tuple(out)


def get_games_for_record(chat_id: int, every: bool = False) -> List[Dict]:
    """The games with money on them (every: all of the group's), oldest first:
    [{id, title, created_at, closure or None}]."""
    with _cursor() as cursor:
        cursor.execute(f"SELECT * FROM game_closures WHERE chat_id = {ph()}", (chat_id,))
        closed = {c["rollcall_id"]: c for c in _money_rows(cursor.fetchall(), CLOSURE_MONEY)}
        only = "" if every else (
            f" AND (id IN (SELECT rollcall_id FROM dues_entries WHERE chat_id = {ph()}) OR id IN "
            f"(SELECT rollcall_id FROM fund_transactions WHERE chat_id = {ph()}) OR id IN "
            f"(SELECT rollcall_id FROM game_closures WHERE chat_id = {ph()}))")
        cursor.execute(f"SELECT id, title, created_at FROM rollcalls WHERE chat_id = {ph()}{only} ORDER BY id",
                       (chat_id,) * (1 if every else 4))
        return [{**dict(r), "closure": closed.get(r["id"])} for r in cursor.fetchall()]


def restore_money_rows(chat_id: int, dues: list, fund: list, closures: list) -> None:
    """Append rows read from a dues record with their own dates and authors.
    For scripts/restore_dues_record.py only: no webhook, nothing updated."""
    mark = _paise_mark(chat_id)
    with _cursor(commit=True) as cursor:
        for table, rows in (("dues_entries", dues), ("fund_transactions", fund), ("game_closures", closures)):
            for row in rows:
                row = {"chat_id": chat_id, **row, "paise": mark}
                cursor.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join([ph()] * len(row))})",
                               tuple(row.values()))


def get_all_chat_ids_with_dues() -> List[int]:
    """Chat ids where dues is enabled and the weekly auto-nudge is on."""
    try:
        with _cursor() as cursor:
            true_val = "TRUE" if db_type == "postgresql" else "1"
            cursor.execute(
                f"""SELECT chat_id FROM chats
                    WHERE dues_enabled = {true_val} AND dues_weekly_nudge = 1"""
            )
            return [row["chat_id"] if isinstance(row, dict) else row[0] for row in cursor.fetchall()]
    except Exception:
        logging.exception("get_all_chat_ids_with_dues failed")
        return []


def get_all_chat_ids_with_dues_report() -> List[int]:
    """Chat ids where dues is enabled and weekly dues report is on."""
    try:
        with _cursor() as cursor:
            true_val = "TRUE" if db_type == "postgresql" else "1"
            cursor.execute(
                f"""SELECT chat_id FROM chats
                    WHERE dues_enabled = {true_val} AND dues_report_enabled = 1"""
            )
            return [row["chat_id"] if isinstance(row, dict) else row[0] for row in cursor.fetchall()]
    except Exception:
        logging.exception("get_all_chat_ids_with_dues_report failed")
        return []


def get_active_group_chat_ids(since_utc: str) -> List[int]:
    """Group chats with at least one rollcall created since the given UTC timestamp."""
    try:
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            cursor.execute(
                f"""SELECT DISTINCT chat_id FROM rollcalls
                    WHERE chat_id < 0 AND created_at >= {ph}""",
                (since_utc,),
            )
            return [row["chat_id"] if isinstance(row, dict) else row[0] for row in cursor.fetchall()]
    except Exception:
        logging.exception("get_active_group_chat_ids failed")
        return []


def get_chat_ids_with_vote_digest() -> List[int]:
    """Chats with bundled vote notices switched on (vote_digest_hours > 0)."""
    try:
        with _cursor() as cursor:
            cursor.execute("SELECT chat_id FROM chats WHERE COALESCE(vote_digest_hours, 0) > 0")
            return [row["chat_id"] if isinstance(row, dict) else row[0] for row in cursor.fetchall()]
    except Exception:
        logging.exception("get_chat_ids_with_vote_digest failed")
        return []


def get_chat_ids_with_weather_alerts() -> List[int]:
    """Chats that asked for a forecast heads-up before games."""
    try:
        with _cursor() as cursor:
            cursor.execute("SELECT chat_id FROM chats WHERE COALESCE(weather_alerts, 0) = 1")
            return [row["chat_id"] if isinstance(row, dict) else row[0] for row in cursor.fetchall()]
    except Exception:
        logging.exception("get_chat_ids_with_weather_alerts failed")
        return []


def get_top_teammates(chat_id: int, user_id: int, limit: int = 3) -> List[Dict]:
    """Who this member has played the most completed games alongside.

    "Played" is the one shared rule (_completed_sql + _user_played_sql /
    _proxy_played_sql), so these counts never disagree with /stats. Guest
    names merged into the member count as the member's own games; other
    guests appear under their guest name. Returns [{name, games}], most first.
    """
    try:
        aliases = _merged_alias_names(chat_id, user_id)
        with _cursor() as cursor:
            ph = "%s" if db_type == "postgresql" else "?"
            # "I played game r": my own IN row, or a merged alias's.
            i_played = (f"(EXISTS (SELECT 1 FROM users u WHERE u.rollcall_id = r.id "
                        f"AND u.user_id = {ph} AND {_user_played_sql('u', 'r')})")
            i_played_params: tuple = (user_id,)
            not_alias, not_alias_params = "", ()
            if aliases:
                alias_in = ",".join(["LOWER(" + ph + ")"] * len(aliases))
                i_played += (f" OR EXISTS (SELECT 1 FROM proxy_users p WHERE p.rollcall_id = r.id "
                             f"AND LOWER(p.name) IN ({alias_in}) AND {_proxy_played_sql('p', 'r')})")
                i_played_params += tuple(aliases)
                not_alias = f"AND LOWER(p2.name) NOT IN ({alias_in})"
                not_alias_params = tuple(aliases)
            i_played += ")"
            # One row per person per game, keyed on identity — a member by
            # user id, a guest by lower-cased name — so two members sharing a
            # first name stay two people (tests/test_stats_identity_guard.py).
            cursor.execute(f"""
                SELECT MAX(name) AS name, COUNT(*) AS games FROM (
                    SELECT u2.first_name AS name, 'u' || CAST(u2.user_id AS TEXT) AS who_key
                    FROM rollcalls r
                    JOIN users u2 ON u2.rollcall_id = r.id
                    WHERE r.chat_id = {ph} AND {_completed_sql('r')}
                      AND u2.user_id != {ph} AND {_user_played_sql('u2', 'r')}
                      AND {i_played}
                    UNION ALL
                    SELECT p2.name, 'p' || LOWER(p2.name)
                    FROM rollcalls r
                    JOIN proxy_users p2 ON p2.rollcall_id = r.id
                    WHERE r.chat_id = {ph} AND {_completed_sql('r')}
                      AND {_proxy_played_sql('p2', 'r')} {not_alias}
                      AND {i_played}
                ) t
                GROUP BY who_key
                ORDER BY games DESC, MAX(name)
                LIMIT {ph}
            """, (chat_id, user_id, *i_played_params,
                  chat_id, *not_alias_params, *i_played_params, limit))
            return [{"name": row["name"] if isinstance(row, dict) else row[0],
                     "games": int(row["games"] if isinstance(row, dict) else row[1])}
                    for row in cursor.fetchall()]
    except Exception:
        logging.exception("get_top_teammates failed")
        return []


# ── Teams ──────────────────────────────────────────────────────────────────

def get_team_rows(rollcall_id: int) -> List[Dict]:
    """Every player placed on a team for this rollcall: who_key, name, team_no,
    position (their spot on the pitch, or None — services/lineup.py)."""
    with _cursor() as cursor:
        ph = "%s" if db_type == "postgresql" else "?"
        cursor.execute(
            f"SELECT who_key, name, team_no, position FROM rollcall_teams WHERE rollcall_id = {ph} "
            f"ORDER BY team_no, updated_at, who_key",
            (rollcall_id,))
        return [dict(r) for r in cursor.fetchall()]


def replace_team_rows(rollcall_id: int, rows: List[Dict], moved_by: str) -> None:
    """Set the whole team sheet at once (a fresh split or a reshuffle).
    rows: [{who_key, name, team_no}]."""
    with _cursor(commit=True) as cursor:
        ph = "%s" if db_type == "postgresql" else "?"
        cursor.execute(f"DELETE FROM rollcall_teams WHERE rollcall_id = {ph}", (rollcall_id,))
        for r in rows:
            cursor.execute(
                f"INSERT INTO rollcall_teams (rollcall_id, who_key, name, team_no, moved_by) "
                f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph})",
                (rollcall_id, r["who_key"], r["name"], int(r["team_no"]), moved_by))


def set_team_player(rollcall_id: int, who_key: str, name: str, team_no: int, moved_by: str) -> None:
    """Put one player on a team (insert, or move them if already placed)."""
    set_team_players(rollcall_id, [{"who_key": who_key, "name": name, "team_no": team_no}], moved_by)


def set_team_players(rollcall_id: int, rows: List[Dict], moved_by: str) -> None:
    """set_team_player for several players in one transaction — a swap must
    never land half-done. rows: [{who_key, name, team_no}], plus "position"
    when the caller sets the pitch spot too (absent = leave it as it is)."""
    with _cursor(commit=True) as cursor:
        ph = "%s" if db_type == "postgresql" else "?"
        for r in rows:
            has_pos = "position" in r
            pos_sql = f", position = {ph}" if has_pos else ""
            pos_val = (r["position"],) if has_pos else ()
            cursor.execute(
                f"UPDATE rollcall_teams SET team_no = {ph}, name = {ph}, moved_by = {ph}{pos_sql}, "
                f"updated_at = CURRENT_TIMESTAMP WHERE rollcall_id = {ph} AND who_key = {ph}",
                (int(r["team_no"]), r["name"], moved_by, *pos_val, rollcall_id, r["who_key"]))
            if cursor.rowcount == 0:
                cursor.execute(
                    f"INSERT INTO rollcall_teams (rollcall_id, who_key, name, team_no, moved_by, position) "
                    f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph})",
                    (rollcall_id, r["who_key"], r["name"], int(r["team_no"]), moved_by,
                     r.get("position")))


def remove_team_players(rollcall_id: int, who_keys) -> None:
    """Take players off the team sheet (they are no longer IN)."""
    keys = list(who_keys)
    if not keys:
        return
    with _cursor(commit=True) as cursor:
        ph = "%s" if db_type == "postgresql" else "?"
        cursor.execute(
            f"DELETE FROM rollcall_teams WHERE rollcall_id = {ph} "
            f"AND who_key IN ({','.join([ph] * len(keys))})",
            (rollcall_id, *keys))


TEAM_VERSIONS_KEPT = 5


def add_team_version(rollcall_id: int, teams_count: int, sheet: List[Dict], lineup: Optional[str],
                     published_by: str, published_by_id: int) -> int:
    """Save a published sheet as the next version; keeps only the newest
    TEAM_VERSIONS_KEPT for the rollcall. Returns its version number."""
    with _cursor(commit=True) as cursor:
        p = ph()
        cursor.execute(f"SELECT COALESCE(team_version_seq, 0) AS n FROM rollcalls WHERE id = {p}", (rollcall_id,))
        row = cursor.fetchone()
        cursor.execute(f"SELECT COALESCE(MAX(version_no), 0) AS n FROM rollcall_team_versions "
                       f"WHERE rollcall_id = {p}", (rollcall_id,))
        no = max(int((row or {"n": 0})["n"] or 0), int(cursor.fetchone()["n"] or 0)) + 1
        cursor.execute(f"UPDATE rollcalls SET team_version_seq = {p} WHERE id = {p}", (no, rollcall_id))
        cursor.execute(
            f"INSERT INTO rollcall_team_versions (rollcall_id, version_no, teams_count, sheet, lineup, "
            f"published_by, published_by_id) VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p})",
            (rollcall_id, no, int(teams_count), json.dumps(sheet), lineup, published_by, published_by_id))
        cursor.execute(f"DELETE FROM rollcall_team_versions WHERE rollcall_id = {p} AND version_no <= {p}",
                       (rollcall_id, no - TEAM_VERSIONS_KEPT))
        return no


def list_team_versions(rollcall_id: int) -> List[Dict]:
    """Saved versions, newest first: version_no, teams_count, sheet (parsed),
    lineup (raw JSON text), published_by, published_at."""
    with _cursor() as cursor:
        cursor.execute(
            f"SELECT version_no, teams_count, sheet, lineup, published_by, published_at "
            f"FROM rollcall_team_versions WHERE rollcall_id = {ph()} ORDER BY version_no DESC",
            (rollcall_id,))
        out = []
        for r in cursor.fetchall():
            d = dict(r)
            try:
                d["sheet"] = json.loads(d["sheet"] or "[]")
            except (TypeError, ValueError):
                d["sheet"] = []
            out.append(d)
        return out


def count_team_versions(rollcall_id: int) -> int:
    with _cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) AS n FROM rollcall_team_versions WHERE rollcall_id = {ph()}",
                       (rollcall_id,))
        return int(cursor.fetchone()["n"] or 0)


def get_team_changes(rollcall_id: int, limit: int = 5) -> List[Dict]:
    """A game's latest team changes, newest first: the activity-log rows
    services/teams.log_change writes ({admin_name, details, created_at})."""
    with _cursor() as cursor:
        cursor.execute(
            f"SELECT admin_name, details, created_at FROM admin_actions "
            f"WHERE rollcall_id = {ph()} AND action_type = 'teams' "
            f"ORDER BY id DESC LIMIT {int(limit)}", (rollcall_id,))
        return [dict(r) for r in cursor.fetchall()]


def clear_team_versions(rollcall_id: int) -> int:
    """Delete every saved version of this rollcall; returns how many."""
    with _cursor(commit=True) as cursor:
        cursor.execute(f"DELETE FROM rollcall_team_versions WHERE rollcall_id = {ph()}", (rollcall_id,))
        return int(cursor.rowcount or 0)


def restore_team_sheet(rollcall_id: int, teams_count: int, sheet: List[Dict], lineup: Optional[str],
                       moved_by: str) -> None:
    """Put a saved sheet back in one transaction: rows with their pitch
    spots, the number of teams and the lineup settings."""
    with _cursor(commit=True) as cursor:
        p = ph()
        cursor.execute(f"DELETE FROM rollcall_teams WHERE rollcall_id = {p}", (rollcall_id,))
        for r in sheet:
            cursor.execute(
                f"INSERT INTO rollcall_teams (rollcall_id, who_key, name, team_no, moved_by, position) "
                f"VALUES ({p}, {p}, {p}, {p}, {p}, {p})",
                (rollcall_id, r["who_key"], r.get("name"), int(r["team_no"]), moved_by, r.get("position")))
        cursor.execute(f"UPDATE rollcalls SET teams_count = {p}, lineup = {p} WHERE id = {p}",
                       (int(teams_count), lineup, rollcall_id))


# Initialize database on import
init_db()
