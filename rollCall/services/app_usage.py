"""
How a group uses the app outside Telegram — the Mini App inside Telegram,
the page in a browser, or the installed app (PWA) — per group, per day.

Counted from what the page already does:
  * opens — the first heartbeat of each page session (sessionStorage id),
    tagged with the surface the page is running in;
  * web votes — the visitor's own vote and an admin's "Add someone", by
    surface;
  * all votes, from every surface (Telegram commands and buttons, web, the
    API) — counted where every vote lands (services.voting / services.proxy
    *_locked, via @counts_vote), so the web's share is web ÷ all.

One row per (group, day, surface, viewer). A signed-in viewer is 'u<id>';
anyone else is 'a<hash>' — a hash of the address keyed by the day and a
server secret, so no address is stored and the same visitor can't be
followed across days. People who aren't signed in are therefore counted
once per day they visit, not once overall; the summary says so.

Like services/api_usage: a dict increment on the hot path, flushed to
app_usage_daily once a minute from the periodic tick, RETENTION_DAYS kept.
"""
import functools
import hashlib
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

import db

SURFACES = ("miniapp", "browser", "app")
LABELS = {"miniapp": "Mini App", "browser": "Browser", "app": "Installed app"}   # ✈️ Mini App = inside Telegram
ICONS = {"miniapp": "✈️", "browser": "🌐", "app": "📲"}
ALL = "all"
RETENTION_DAYS = 400
WINDOW_DAYS = 30
_MAX_SESSIONS_PER_DAY = 200_000   # bounds memory if something floods heartbeats

_pending: dict = {}      # (chat_id, day, surface, viewer) -> [opens, votes]
_sessions: dict = {}     # day -> {(chat_id, session_id)}
_lock = threading.Lock()


def _ph() -> str:
    return "%s" if db.db_type == "postgresql" else "?"


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def clean_surface(surface) -> str:
    """What the page said it runs in; anything else counts as a browser."""
    return surface if surface in SURFACES else "browser"


def viewer_key(user_id: Optional[int], address: Optional[str]) -> str:
    if isinstance(user_id, int) and user_id > 0:
        return f"u{user_id}"
    pepper = (os.environ.get("IDENTITY_SECRET") or os.environ.get("TELEGRAM_TOKEN")
              or os.environ.get("API_KEY") or "")
    raw = f"{_today()}|{address or '-'}|{pepper}".encode()
    return "a" + hashlib.sha256(raw).hexdigest()[:16]


def _add(chat_id: int, surface: str, viewer: str, opens: int = 0, votes: int = 0) -> None:
    key = (int(chat_id), _today(), surface, viewer)
    row = _pending.setdefault(key, [0, 0])
    row[0] += opens
    row[1] += votes


def _claim_session(chat_id: int, session_id: str) -> bool:
    """True the first time this page session is seen today."""
    day = _today()
    with _lock:
        for d in [d for d in _sessions if d != day]:
            del _sessions[d]
        seen = _sessions.setdefault(day, set())
        k = (int(chat_id), str(session_id)[:64])
        if k in seen or len(seen) >= _MAX_SESSIONS_PER_DAY:
            return False
        seen.add(k)
        return True


def record_open(chat_id: int, surface: str, viewer, session_id: str) -> None:
    """Hot path (every heartbeat, every 30s per open page). Counts a page
    session once. `viewer` may be a callable — it is only called for a new
    session, so the heartbeat doesn't verify a token every 30 seconds.
    Never raises."""
    try:
        if not _claim_session(chat_id, session_id):
            return
        key = viewer() if callable(viewer) else viewer
        with _lock:
            _add(chat_id, clean_surface(surface), key, opens=1)
    except Exception:
        logging.exception("app_usage.record_open")


def record_web_vote(chat_id: int, surface: str, viewer: str) -> None:
    """A vote cast on the page (own vote or Add someone). Never raises."""
    try:
        with _lock:
            _add(chat_id, clean_surface(surface), viewer, votes=1)
    except Exception:
        logging.exception("app_usage.record_web_vote")


def count_vote(chat_id: int) -> None:
    """A vote from any surface. Never raises."""
    try:
        with _lock:
            _add(chat_id, ALL, "", votes=1)
    except Exception:
        logging.exception("app_usage.count_vote")


def counts_vote(fn):
    """Decorator for the *_locked vote functions every surface ends in: a
    call that returns (not raises) and changed something is one vote."""
    @functools.wraps(fn)
    def wrapper(chat_id, *args, **kwargs):
        result = fn(chat_id, *args, **kwargs)
        if not (isinstance(result, dict) and result.get("action") == "already"):
            count_vote(chat_id)
        return result
    return wrapper


def flush() -> int:
    """Add the in-memory counts to app_usage_daily. Returns rows written."""
    with _lock:
        pending = dict(_pending)
        _pending.clear()
    if not pending:
        return 0
    try:
        ph = _ph()
        ex = "EXCLUDED" if db.db_type == "postgresql" else "excluded"
        with db._cursor(commit=True) as cursor:
            for (chat_id, day, surface, viewer), (opens, votes) in pending.items():
                cursor.execute(
                    f"INSERT INTO app_usage_daily (chat_id, day, surface, viewer, opens, votes) "
                    f"VALUES ({ph},{ph},{ph},{ph},{ph},{ph}) "
                    f"ON CONFLICT (chat_id, day, surface, viewer) DO UPDATE SET "
                    f"opens = app_usage_daily.opens + {ex}.opens, "
                    f"votes = app_usage_daily.votes + {ex}.votes",
                    (chat_id, day, surface, viewer, opens, votes))
        return len(pending)
    except Exception:
        with _lock:   # put them back; the next tick retries
            for k, v in pending.items():
                row = _pending.setdefault(k, [0, 0])
                row[0] += v[0]
                row[1] += v[1]
        logging.exception("app_usage.flush failed")
        return 0


def prune() -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")
    with db._cursor(commit=True) as cursor:
        cursor.execute(f"DELETE FROM app_usage_daily WHERE day < {_ph()}", (cutoff,))
        return cursor.rowcount or 0


def reset_for_tests() -> None:
    with _lock:
        _pending.clear()
        _sessions.clear()


# ── Reading ──────────────────────────────────────────────────────────────────

def _since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=max(1, days) - 1)).strftime("%Y-%m-%d")


def _rows(chat_id: Optional[int], days: int) -> list:
    flush()   # so a reader sees the last minute too
    ph = _ph()
    where, params = f"day >= {ph}", [_since(days)]
    if chat_id is not None:
        where += f" AND chat_id = {ph}"
        params.append(chat_id)
    with db._cursor() as cursor:
        cursor.execute(
            f"SELECT chat_id, surface, viewer, SUM(opens) AS opens, SUM(votes) AS votes "
            f"FROM app_usage_daily WHERE {where} GROUP BY chat_id, surface, viewer", tuple(params))
        return [dict(r) for r in cursor.fetchall()]


def _summarise(rows: list, days: int) -> dict:
    by = {s: {"surface": s, "label": LABELS[s], "people": 0, "signed_in": 0, "opens": 0, "votes": 0}
          for s in SURFACES}
    all_votes = 0
    signed_in, visits = set(), 0
    for r in rows:
        s, v = r["surface"], r["viewer"] or ""
        if s == ALL:
            all_votes += int(r["votes"] or 0)
            continue
        if s not in by:
            continue
        b = by[s]
        b["people"] += 1
        b["opens"] += int(r["opens"] or 0)
        b["votes"] += int(r["votes"] or 0)
        if v.startswith("u"):
            b["signed_in"] += 1
            signed_in.add(v)
        else:
            visits += 1
    web_votes = sum(b["votes"] for b in by.values())
    all_votes = max(all_votes, web_votes)   # counting began mid-window: never below the web's own
    return {
        "days": days,
        "surfaces": [by[s] for s in SURFACES],
        "signed_in_people": len(signed_in),
        "guest_visits": visits,
        "opens": sum(b["opens"] for b in by.values()),
        "web_votes": web_votes,
        "all_votes": all_votes,
        "web_vote_share": round(100 * web_votes / all_votes) if all_votes else 0,
    }


def can_see(user_id) -> bool:
    """Usage numbers are for the app owner only (config.ADMINS — the same
    people as /health), not group admins or members (user's decision
    2026-12-01). The one rule every surface asks."""
    try:
        from config import ADMINS
        return isinstance(user_id, int) and user_id in ADMINS
    except Exception:
        return False


def summary(chat_id: int, days: int = WINDOW_DAYS) -> dict:
    """One group's use of the app over the last `days` days, plus how many
    have the bell on and how many members have no Telegram."""
    try:
        out = _summarise(_rows(chat_id, days), days)
    except Exception:
        logging.exception("app_usage.summary chat=%s", chat_id)
        out = _summarise([], days)
    out["bell_on"] = _bell_count(chat_id)
    out["email_only_members"] = _email_only_count(chat_id)
    return out


def _bell_count(chat_id: int) -> int:
    try:
        chat = db.get_or_create_chat(chat_id) or {}
        token = chat.get("group_web_token")
        if not token:
            return 0
        ph = _ph()
        with db._cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) AS n FROM push_subscriptions WHERE group_token = {ph} AND active = {ph}",
                (token, True if db.db_type == "postgresql" else 1))
            r = cursor.fetchone()
            return int((r["n"] if isinstance(r, dict) or hasattr(r, "keys") else r[0]) or 0)
    except Exception:
        logging.exception("app_usage bell count chat=%s", chat_id)
        return 0


def _email_only_count(chat_id: int) -> int:
    try:
        from identity_space import is_local_user
        return sum(1 for m in db.get_active_members(chat_id) if is_local_user(m.get("user_id")))
    except Exception:
        logging.exception("app_usage email-only count chat=%s", chat_id)
        return 0


def render_text(s: dict) -> str:
    """For /group_health — plain text."""
    lines = [f"📱 App use outside Telegram chat — last {s['days']} days"]
    if not s["opens"] and not s["web_votes"]:
        lines.append("Nobody has opened the group page yet.")
    else:
        lines.append(unique_line(s))
    for b in s["surfaces"]:
        if b["people"] or b["opens"]:
            lines.append(f"{ICONS[b['surface']]} {b['label']}: {b['opens']} opens · {b['people']} "
                         f"{'person' if b['people'] == 1 else 'people'} · {b['votes']} votes")
    if s["all_votes"]:
        lines.append(f"🗳 Votes on the web: {s['web_votes']} of {s['all_votes']} ({s['web_vote_share']}%)")
    lines.append(f"🔔 Bell on: {s['bell_on']} · ✉️ Members without Telegram: {s['email_only_members']}")
    if s["guest_visits"]:
        lines.append("People not signed in are counted once per day they visit.")
    return "\n".join(lines)


def unique_line(s: dict) -> str:
    """'👤 27 unique people signed in · 5 visits not signed in' — the surface
    rows count someone who uses two of them in both; this counts them once."""
    n = s["signed_in_people"]
    line = f"👤 {n} unique {'person' if n == 1 else 'people'} signed in"
    if s["guest_visits"]:
        line += f" · {s['guest_visits']} visit{'' if s['guest_visits'] == 1 else 's'} not signed in"
    return line


def all_groups(days: int = WINDOW_DAYS, top: int = 5) -> dict:
    """Every group at once, for the bot owner's /health."""
    try:
        rows = _rows(None, days)
    except Exception:
        logging.exception("app_usage.all_groups")
        rows = []
    per: dict = {}
    for r in rows:
        per.setdefault(int(r["chat_id"]), []).append(r)
    groups = []
    for cid, rs in per.items():
        s = _summarise(rs, days)
        if s["opens"] or s["web_votes"]:
            s["chat_id"] = cid
            groups.append(s)
    total = _summarise(rows, days)
    groups.sort(key=lambda g: (g["opens"], g["web_votes"]), reverse=True)
    return {"days": days, "groups_using": len(groups), "total": total, "top": groups[:top]}


def owner_report(days: int = WINDOW_DAYS) -> dict:
    """Every group side by side, for the owner's web page — all groups that
    used the app in the window (not just the top few), each named."""
    a = all_groups(days, top=10 ** 6)
    for g in a["top"]:
        name = ""
        try:
            name = (db.get_or_create_chat(g["chat_id"]) or {}).get("group_name") or ""
        except Exception:
            logging.exception("app_usage.owner_report name chat=%s", g["chat_id"])
        g["name"] = name or f"Group {g['chat_id']}"
    return {"days": a["days"], "groups_using": a["groups_using"], "total": a["total"], "groups": a["top"]}


def owner_lines(days: int = WINDOW_DAYS) -> list:
    """Short block for /health."""
    a = all_groups(days)
    t = a["total"]
    by = {b["surface"]: b for b in t["surfaces"]}
    lines = [f"📱 App use ({days}d): {a['groups_using']} group(s) · {t['opens']} opens — "
             + " · ".join(f"{LABELS[s]} {by[s]['opens']}" for s in SURFACES)
             + (f" · web votes {t['web_vote_share']}% of {t['all_votes']}" if t["all_votes"] else ""),
             "   " + unique_line(t)]
    for g in a["top"]:
        name = ""
        try:
            name = (db.get_or_create_chat(g["chat_id"]) or {}).get("group_name") or ""
        except Exception:
            pass
        lines.append(f"   {name or g['chat_id']}: {g['opens']} opens, {g['web_votes']} web votes")
    return lines
