"""One fingerprint of everything a group's pages show — web and Telegram in step.

The web page and the bot read the same data; what drifts is what is already
ON SCREEN: an open web page, a "Who still owes" panel, a penalty panel. Each
of them compares `chat_rev(chat_id)` with the one it was drawn at and redraws
when it moved — the page on its 20 s /presence poll, the Telegram views in
`live_sync` — whatever surface made the change.

The rev is: the open lists in memory (`services/web.lists_rev`) + one small
query per table the group's pages show. EVERY table in the schema is listed
in SHOWN or NOT_SHOWN below; tests/test_sync_tables.py fails on a table in
neither, so a new table can't silently fall out of the sync.

Columns that change without anything a person sees changing (a reminder's
"sent" stamp, last_seen, an API key's last use) are left out: they'd reload
every open page for nothing.

Cost: cached per group; recomputed only after a commit on any connection
(`db.write_seq`), and at least every CACHE_SECONDS.
"""
import hashlib
import logging
import time

import db

CACHE_SECONDS = 30

# table → SQL over ONE group ({ph} = the chat id, once). Append-only tables:
# a count and the newest id are enough. Tables whose rows change: the rows.
_OPEN_RC = "SELECT id FROM rollcalls WHERE chat_id = {ph}"
SHOWN = {
    "chats": "SELECT shh_mode, admin_rights, timezone, absent_limit, ghost_tracking_enabled, group_name, "
             "upi_vpa, treasury_upi, dues_round_step, currency, penalty_late_t1, penalty_late_t2, "
             "penalty_late_t3, penalty_ditch, dues_enabled, join_approval, buzz_mute_after, late_tags_off, "
             "dues_self_paid_mode, auto_buzz_hours, reminder_before_close_hours, reminder_after_open_hours, "
             "dues_weekly_nudge, dues_report_enabled, collector_rotation, dues_epoch, admin_source, "
             "vote_digest_hours, weather_alerts, teams_enabled, sport FROM chats WHERE chat_id = {ph}",
    "rollcalls": "SELECT id, title, in_list_limit, finalize_date, location, event_fee, is_active, ended_at, "
                 "absent_marked, collector_uid, collector_name, collector_paid_ground, collector_upi, "
                 "is_cancelled, teams_count, teams_locked, teams_published_at, lineup, team_version_seq "
                 "FROM rollcalls WHERE chat_id = {ph} ORDER BY id",
    "users": "SELECT COUNT(*), MAX(updated_at), MAX(id) FROM users WHERE rollcall_id IN (" + _OPEN_RC + ")",
    "proxy_users": "SELECT COUNT(*), MAX(updated_at), MAX(id) FROM proxy_users WHERE rollcall_id IN (" + _OPEN_RC + ")",
    "rollcall_teams": "SELECT rollcall_id, who_key, name, team_no, position FROM rollcall_teams "
                      "WHERE rollcall_id IN (SELECT id FROM rollcalls WHERE chat_id = {ph} AND is_active = {true}) "
                      "ORDER BY rollcall_id, who_key",
    "rollcall_team_versions": "SELECT rollcall_id, version_no FROM rollcall_team_versions "
                              "WHERE rollcall_id IN (" + _OPEN_RC + ") ORDER BY rollcall_id, version_no",
    "admin_actions": "SELECT COUNT(*), MAX(id) FROM admin_actions WHERE chat_id = {ph}",
    "dues_entries": "SELECT COUNT(*), MAX(id) FROM dues_entries WHERE chat_id = {ph}",
    "fund_transactions": "SELECT COUNT(*), MAX(id) FROM fund_transactions WHERE chat_id = {ph}",
    "game_closures": "SELECT id, rollcall_id, collector_uid, collector_name, collector_paid_ground, collector_upi "
                     "FROM game_closures WHERE chat_id = {ph} ORDER BY id",
    "ghost_records": "SELECT id, user_id, proxy_name, user_name, ghost_count FROM ghost_records "
                     "WHERE chat_id = {ph} ORDER BY id",
    "ghost_events": "SELECT COUNT(*), MAX(id) FROM ghost_events WHERE chat_id = {ph}",
    "late_arrivals": "SELECT COUNT(*), MAX(id) FROM late_arrivals WHERE chat_id = {ph}",
    "late_drops": "SELECT COUNT(*), MAX(id) FROM late_drops WHERE chat_id = {ph}",
    "penalty_tiers": "SELECT id, name, amount, description, late_minutes_threshold, is_ditch FROM penalty_tiers "
                     "WHERE chat_id = {ph} ORDER BY id",
    "templates": "SELECT * FROM templates WHERE chatid = {ph} ORDER BY id",
    "scheduled_rollcalls": "SELECT * FROM scheduled_rollcalls WHERE chat_id = {ph} ORDER BY id",
    "chat_members": "SELECT user_id, first_name, username, is_active FROM chat_members WHERE chat_id = {ph} "
                    "ORDER BY user_id",
    "join_requests": "SELECT user_id, name, status FROM join_requests WHERE chat_id = {ph} ORDER BY user_id",
    "web_admins": "SELECT * FROM web_admins WHERE chat_id = {ph} ORDER BY id",
    "identity_links": "SELECT id, alias_proxy_name, canonical_user_id, canonical_proxy_name, status "
                      "FROM identity_links WHERE chat_id = {ph} ORDER BY id",
    "api_tokens": "SELECT token_hash, label, scopes, expires_at, revoked_at, partner, rotated_to FROM api_tokens "
                  "WHERE chat_id = {ph} ORDER BY token_hash",
    "webhook_endpoints": "SELECT id, url, events, active FROM webhook_endpoints WHERE chat_id = {ph} ORDER BY id",
}

NOT_SHOWN = {
    "account_merges": "a saved copy of two accounts before they were merged; no page reads it",
    "api_hits": "rate-limit buckets",
    "api_idempotency": "replay store",
    "api_key_usage": "usage dashboard counts every call — reloading on each would never stop",
    "app_usage_daily": "page-open counts: every open of the page changes it",
    "web_view_stats": "view counter: every open of the page changes it",
    "buzz_log": "who was pinged when; the mute list is chats.buzz_mute_after",
    "email_login_codes": "sign-in codes",
    "email_outbox": "mail queue",
    "guests": "permanent guest ids, read by nothing yet (services/guest_ids)",
    "guest_names": "permanent guest ids, read by nothing yet",
    "guest_games": "permanent guest ids, read by nothing yet",
    "ghost_selections": "a Telegram review's unsaved ticks (crash recovery)",
    "member_login_tokens": "sign-in tokens",
    "principal_bindings": "account links, not group data",
    "principals": "account data; names reach the group through chat_members / votes",
    "proxy_stats": "legacy counters, never shown (tests/test_no_counter_reads.py)",
    "user_stats": "legacy counters, never shown (tests/test_no_counter_reads.py)",
    "rollcall_stats": "legacy counters, never shown",
    "push_subscriptions": "a device's bell",
    "sqlite_sequence": "SQLite internals",
    "system_config": "bot-wide settings, not one group's",
    "web_direct_login_tokens": "sign-in tokens",
    "web_verify_tokens": "sign-in tokens",
    "webhook_deliveries": "delivery attempts",
}

_cache: dict = {}   # chat_id → (write_seq, at, rev)


def _db_part(chat_id: int) -> list:
    ph = db.ph()
    true = "TRUE" if db.db_type == "postgresql" else "1"
    out = []
    with db._cursor() as cur:
        for table, sql in SHOWN.items():
            q = sql.format(ph=ph, true=true)
            try:
                cur.execute(q, (chat_id,))
                # Values, not row objects: a sqlite3.Row's repr is its
                # memory address, which made every pass look like a change.
                out.append((table, [tuple(r) for r in cur.fetchall()]))
            except Exception:
                # One table failing (a column renamed) must not blank the
                # rest; log it so the gap is seen.
                logging.exception("[sync] fingerprint of %s failed", table)
                if db.db_type == "postgresql":
                    cur.connection.rollback()
                out.append((table, "?"))
    return out


def chat_rev(chat_id: int) -> str:
    """16 hex chars that change whenever anything a group's pages show changes."""
    from services.web import lists_rev
    seq = db.write_seq()
    now = time.monotonic()
    hit = _cache.get(chat_id)
    if hit and hit[0] == seq and now - hit[1] < CACHE_SECONDS:
        db_rev = hit[2]
    else:
        db_rev = hashlib.sha256(repr(_db_part(chat_id)).encode()).hexdigest()[:16]
        _cache[chat_id] = (seq, now, db_rev)
        if len(_cache) > 2000:
            _cache.pop(next(iter(_cache)))
    return hashlib.sha256((lists_rev(chat_id) + db_rev).encode()).hexdigest()[:16]
