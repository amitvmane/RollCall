"""
A group's recent activity, newest first — for the group's web page.

A Telegram group sees every change in its chat; a web-only group has only
push/email per person, so its members had nowhere to see "who changed what".
This feed is read from tables that already exist (no new table): rollcalls
opened and closed, each person's latest vote on recent games, late drop-outs,
people who joined, and changes to a game's time / place / fee / limit /
title. A vote changed twice shows once, as it stands now — the vote rows keep
only the latest state.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import db

WINDOW_DAYS = 14
LIMIT = 60

# Admin actions worth showing members, with how to say them. Money, admin
# grants and identity merges stay in the admin audit log.
_ACTIONS = {
    "location": "📍 {who} set the place{rc}: {details}",
    "event_fee": "💰 {who} set the fee{rc}: {details}",
    "set_limit": "👥 {who} set the limit{rc}: {details}",
    "set_rollcall_time": "🗓 {who} set the time{rc}: {details}",
    "set_title": "✏️ {who} renamed a game to {target}",
    "cancel_rollcall": "❌ {who} cancelled {target}",
}
_VOTE = {"in": "✅ {name} is IN for {rc}", "out": "❌ {name} is OUT of {rc}",
         "maybe": "🤔 {name} is MAYBE for {rc}", "waitlist": "⏳ {name} is waiting for {rc}"}


def _ph() -> str:
    return "%s" if db.db_type == "postgresql" else "?"


def _iso(ts) -> str | None:
    """A DB timestamp (UTC) or epoch seconds → ISO 8601 UTC."""
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts, timezone.utc).isoformat()
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).isoformat()


def _title(t) -> str:
    return f"'{t}'" if t and t != "<Empty>" else "a game"


def feed(chat_id: int, days: int = WINDOW_DAYS, limit: int = LIMIT) -> list[dict]:
    """[{at, kind, text}] newest first, at most `limit`."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    since_epoch = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())
    ph = _ph()
    out: list[dict] = []
    try:
        with db._cursor() as c:
            c.execute(f"SELECT id, title, created_at, ended_at FROM rollcalls "
                      f"WHERE chat_id = {ph} AND (created_at >= {ph} OR ended_at >= {ph})",
                      (chat_id, since, since))
            rcs = {int(r[0]): r for r in c.fetchall()}
            for rid, (_id, title, created, ended) in rcs.items():
                if created is not None and _iso(created) >= _iso(since):
                    out.append({"at": _iso(created), "kind": "opened", "text": f"📣 {_title(title)} opened"})
                if ended is not None:
                    out.append({"at": _iso(ended), "kind": "closed", "text": f"🏁 {_title(title)} closed"})
            if rcs:
                ids = list(rcs)
                marks = ", ".join([ph] * len(ids))
                c.execute(f"SELECT rollcall_id, first_name, username, status, updated_at FROM users "
                          f"WHERE rollcall_id IN ({marks}) AND updated_at >= {ph}", (*ids, since))
                for rid, first, uname, status, at in c.fetchall():
                    tpl = _VOTE.get(str(status).lower())
                    if tpl:
                        out.append({"at": _iso(at), "kind": "vote",
                                    "text": tpl.format(name=first or uname or "Someone", rc=_title(rcs[int(rid)][1]))})
                c.execute(f"SELECT rollcall_id, name, status, updated_at FROM proxy_users "
                          f"WHERE rollcall_id IN ({marks}) AND updated_at >= {ph}", (*ids, since))
                for rid, name, status, at in c.fetchall():
                    tpl = _VOTE.get(str(status).lower())
                    if tpl:
                        out.append({"at": _iso(at), "kind": "vote",
                                    "text": tpl.format(name=f"{name} (guest)", rc=_title(rcs[int(rid)][1]))})
            c.execute(f"SELECT l.user_name, l.minutes_before, l.dropped_at, r.title FROM late_drops l "
                      f"JOIN rollcalls r ON r.id = l.rollcall_id WHERE l.chat_id = {ph} AND l.dropped_at >= {ph}",
                      (chat_id, since))
            for name, mins, at, title in c.fetchall():
                hours = f" ({round((mins or 0) / 60, 1):g}h before)" if mins is not None else ""
                out.append({"at": _iso(at), "kind": "late_drop",
                            "text": f"⏰ {name or 'Someone'} dropped out of {_title(title)} late{hours}"})
            c.execute(f"SELECT name, requested_at FROM join_requests WHERE chat_id = {ph} "
                      f"AND status = 'approved' AND requested_at >= {ph}", (chat_id, since_epoch))
            for name, at in c.fetchall():
                out.append({"at": _iso(at), "kind": "joined", "text": f"👋 {name or 'Someone'} joined the group"})
            names = list(_ACTIONS)
            marks = ", ".join([ph] * len(names))
            c.execute(f"SELECT a.action_type, a.admin_name, a.target_name, a.details, a.created_at, r.title "
                      f"FROM admin_actions a LEFT JOIN rollcalls r ON r.id = a.rollcall_id "
                      f"WHERE a.chat_id = {ph} AND a.created_at >= {ph} AND a.action_type IN ({marks})",
                      (chat_id, since, *names))
            for action, who, target, details, at, title in c.fetchall():
                rc = f" for {_title(title)}" if title else ""
                out.append({"at": _iso(at), "kind": "change",
                            "text": _ACTIONS[action].format(who=who or "An admin", rc=rc,
                                                            details=details or "—", target=_title(target))})
    except Exception:
        logging.exception("activity.feed chat=%s", chat_id)
        return []
    out = [e for e in out if e["at"]]
    out.sort(key=lambda e: e["at"], reverse=True)
    return out[:limit]
