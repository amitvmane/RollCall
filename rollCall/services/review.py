"""Monthly and yearly reviews of a group — one counting rule for both.

Every number here is counted from the game rows, for PEOPLE, not rows or
names:
  - a game counts if it was completed (ended, not cancelled);
  - it belongs to the day it was PLAYED (stats.session_display_date's rule:
    its set time, else when it was opened, else when it was closed) in the
    group's time zone — not to when the bot closed it, which after an
    outage can be days later (a 31 Dec game closed on 1 Jan is still 2026);
  - a person is a member with every guest name merged into them (or a
    guest name with the names merged into it), so two of their names on
    one game is ONE game for them and one player in that game;
  - played = IN and not marked absent (the /stats rule);
  - namesakes stay two people, told apart by username (no @) or a number.

The review also says from when the group's games are on record — a group
whose history starts mid-year is reviewed from that day, and says so — and
from when late drops have been recorded (they began in late 2026).

Used by the 1 Jan yearly post and the monthly card (periodic_jobs), /summary,
/stats year|month, and the web Stats tab.
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone

import pytz

import db

_ANSWERS = ("in", "waitlist", "maybe", "out")       # strongest first
_RANK = {a: len(_ANSWERS) - i for i, a in enumerate(_ANSWERS)}
TOP = 10            # ranks shown in "Most games" (ties at the edge included)
TOP_MAX_LINES = 15  # …but never more lines than this


def _zone(name):
    try:
        return pytz.timezone(name or "Asia/Kolkata")
    except Exception:
        return pytz.timezone("Asia/Kolkata")


def _as_dt(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def game_day(row: dict, group_tz) -> date | None:
    """The local day a game was played: its set time (stored in the group's
    zone — naive means local), else opened, else closed (stored UTC)."""
    tz = _zone(row.get("timezone")) if row.get("timezone") else group_tz
    when = _as_dt(row.get("finalize_date"))
    if when is not None:
        return (when.astimezone(tz) if when.tzinfo else when).date()
    for key in ("created_at", "ended_at"):
        when = _as_dt(row.get(key))
        if when is not None:
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return when.astimezone(tz).date()
    return None


def _group_tz(chat_id: int):
    try:
        return _zone((db.get_or_create_chat(chat_id) or {}).get("timezone"))
    except Exception:
        return _zone(None)


def today(chat_id: int) -> date:
    return datetime.now(_group_tz(chat_id)).date()


class _People:
    """Row → person key, folding merged names exactly like the leaderboard
    (services.identity for members, the guest's permanent id for guests —
    services.guest_ids.who)."""

    def __init__(self, chat_id: int):
        from services import guest_ids, identity as identity_svc
        self._svc = identity_svc
        self._chat = chat_id
        self._guests = guest_ids.who(chat_id)
        self._members: dict = {}

    def key(self, row: dict) -> tuple:
        if row["user_id"] is not None:
            uid = int(row["user_id"])
            if uid not in self._members:
                self._members[uid] = self._svc.resolve_canonical(self._chat, user_id=uid)
            c = self._members[uid]
        else:
            c = self._guests.person(row["rollcall_id"], row["name"] or "")
        if c["kind"] == "user":
            return ("real", int(c["user_id"])), None
        return ("proxy", (c["proxy_name"] or "").lower()), c["proxy_name"]


def _labels(chat_id: int, people: dict) -> None:
    """name/username on each person; namesakes told apart."""
    for key, p in people.items():
        if key[0] == "real":
            info = db.get_member_display_info(chat_id, key[1]) or {}
            p["name"] = info.get("first_name") or info.get("username") or p.get("row_name") or "Member"
            p["username"] = info.get("username") or p.get("row_username")
        else:
            p["name"] = p.get("guest_name") or key[1]
            p["username"] = None
    # Namesakes told apart by the one rule every list uses (utils.names):
    # "Amit (amit_k)" — no @, the post would ping them — else (1), (2).
    from utils.names import label_namesakes
    ordered = sorted(people.values(), key=lambda x: str(x["key"]))
    for p, lab in zip(ordered, label_namesakes(
            ordered, name=lambda x: x["name"], is_guest=lambda x: x["key"][0] == "proxy",
            username=lambda x: x.get("username"), guest_mark="")):
        p["name"] = lab


def period(chat_id: int, start: date, end: date) -> dict:
    """Everything a review shows for games played on [start, end) local days.

    {start, end (exclusive), on_record_since (first game day ever, or None),
     games: [{id, title, day, players, late_drops, finalize_date, created_at,
              ended_at}] in play order,
     game_count, turnouts (people-games), avg_players, players (people who
     played), people: [{key, name, kind ('real'|'proxy'), played, voted,
     answers: {in, waitlist, maybe, out}, best_run}] most games first,
     unnamed: the same rows for "+1"s nobody named (guest_ids.nobody): in the
     games' numbers, never ranked or counted as a player,
     best_game, by_month {(y, m): games}, every_game [names],
     longest_run {n, names}, late_drops}"""
    tz = _group_tz(chat_id)
    all_games = db.get_completed_games(chat_id)
    days = {g["id"]: game_day(g, tz) for g in all_games}
    known = [d for d in days.values() if d is not None]
    on_record_since = min(known) if known else None
    games = sorted((g for g in all_games if days[g["id"]] and start <= days[g["id"]] < end),
                   key=lambda g: (days[g["id"]], g["id"]))
    order = {g["id"]: i for i, g in enumerate(games)}

    fold = _People(chat_id)
    people: dict = {}
    for r in db.get_completed_game_rows(chat_id):
        gid = r["rollcall_id"]
        if gid not in order:
            continue
        key, guest_name = fold.key(r)
        p = people.setdefault(key, {"key": key, "kind": key[0], "games": {}})
        if guest_name and (key[0] == "proxy"):
            p["guest_name"] = guest_name
        if key[0] == "real" and r.get("first_name") and order[gid] >= p.get("row_at", -1):
            # The name on their latest game — for a member who has left.
            p["row_name"], p["row_username"], p["row_at"] = r["first_name"], r.get("username"), order[gid]
        g = p["games"].setdefault(gid, {"played": False, "answer": None})
        g["played"] = g["played"] or r["played"]
        if _RANK.get(r["status"], 0) > _RANK.get(g["answer"], 0):
            g["answer"] = r["status"]
    _labels(chat_id, people)

    late = db.get_late_drop_counts_by_game(chat_id)
    arrivals = db.get_late_arrival_counts_by_game(chat_id)
    out_games = []
    for g in games:
        out_games.append({
            "id": g["id"], "title": g.get("title") or "", "day": days[g["id"]],
            "players": sum(1 for p in people.values() if p["games"].get(g["id"], {}).get("played")),
            "late_drops": int(late.get(g["id"], 0)),
            "late_arrivals": int(arrivals.get(g["id"], 0)),
            "finalize_date": g.get("finalize_date"), "created_at": g.get("created_at"),
            "ended_at": g.get("ended_at"),
        })

    n = len(out_games)
    rows = []
    for p in people.values():
        answers = {a: 0 for a in _ANSWERS}
        for g in p["games"].values():
            if g["answer"] in answers:
                answers[g["answer"]] += 1
        run = best = 0
        for g in out_games:
            if p["games"].get(g["id"], {}).get("played"):
                run += 1
                best = max(best, run)
            else:
                run = 0
        rows.append({"key": p["key"], "name": p["name"], "kind": p["kind"],
                     "played": sum(1 for g in p["games"].values() if g["played"]),
                     "voted": len(p["games"]), "answers": answers, "best_run": best})
    rows.sort(key=lambda r: (-r["played"], -r["voted"], r["name"].lower()))

    from services import guest_ids
    unnamed = [r for r in rows if r["kind"] == "proxy"
               and guest_ids.nobody({"kind": "proxy", "proxy_name": people[r["key"]]["guest_name"]})]
    rows = [r for r in rows if r not in unnamed]

    turnouts = sum(g["players"] for g in out_games)
    players = [r for r in rows if r["played"] > 0]
    best_game = max(out_games, key=lambda g: (g["players"], -order[g["id"]])) if out_games else None
    by_month: dict = {}
    for g in out_games:
        k = (g["day"].year, g["day"].month)
        by_month[k] = by_month.get(k, 0) + 1
    top_run = max((r["best_run"] for r in players), default=0)
    return {
        "start": start, "end": end, "on_record_since": on_record_since,
        "games": out_games, "game_count": n, "turnouts": turnouts,
        "avg_players": round(turnouts / n, 1) if n else 0.0,
        "players": len(players), "people": rows, "unnamed": unnamed,
        "best_game": best_game, "by_month": by_month,
        "every_game": [r["name"] for r in players if n and r["played"] == n],
        "longest_run": {"n": top_run,
                        "names": [r["name"] for r in players if top_run and r["best_run"] == top_run]},
        "late_drops": sum(g["late_drops"] for g in out_games),
        "late_arrivals": sum(g["late_arrivals"] for g in out_games),
    }


def _late_since(group_tz):
    return _since(db.get_late_drops_recorded_since(), group_tz)


def _since(value, group_tz):
    when = _as_dt(value)
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(group_tz).date()


def year_review(chat_id: int, year: int, now: date | None = None) -> dict:
    """The year's review: from 1 Jan — or from the group's first game on
    record, if later — to 31 Dec (or today, for the year still running)."""
    now = now or today(chat_id)
    first = date(year, 1, 1)
    end = min(date(year + 1, 1, 1), now + timedelta(days=1))
    r = period(chat_id, first, end)
    since = r["on_record_since"]
    from_record = bool(since and first < since < end)
    r["start"] = since if from_record else first
    r.update(kind="year", year=year, so_far=now < date(year + 1, 1, 1),
             from_record=from_record, late_drops_since=_late_since(_group_tz(chat_id)),
             late_arrivals_since=_since(db.get_late_arrivals_recorded_since(), _group_tz(chat_id)))
    return r


def month_review(chat_id: int, year: int, month: int, now: date | None = None) -> dict:
    now = now or today(chat_id)
    first = date(year, month, 1)
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    end = min(nxt, now + timedelta(days=1))
    r = period(chat_id, first, end)
    since = r["on_record_since"]
    from_record = bool(since and first < since < end)
    r["start"] = since if from_record else first
    r.update(kind="month", year=year, month=month, so_far=now < nxt,
             from_record=from_record, late_drops_since=_late_since(_group_tz(chat_id)),
             late_arrivals_since=_since(db.get_late_arrivals_recorded_since(), _group_tz(chat_id)))
    return r


# ── Text (plain — no Markdown, names are never escaped wrong) ────────────────

def _d(day: date, with_year: bool = False) -> str:
    return f"{day.day} {day.strftime('%b')}" + (f" {day.year}" if with_year else "")


def _who(p: dict) -> str:
    return p["name"] + (" (guest)" if p["kind"] == "proxy" else "")


def _names(names: list, limit: int = 6) -> str:
    shown = ", ".join(names[:limit])
    return shown + (f" and {len(names) - limit} more" if len(names) > limit else "")


def top_players(r: dict) -> list[tuple[int, dict]]:
    """[(rank, person)] — competition ranking (1, 2, 2, 4) by games played;
    ranks up to TOP, ties at the edge included, at most TOP_MAX_LINES."""
    out, rank, last = [], 0, None
    for i, p in enumerate(x for x in r["people"] if x["played"] > 0):
        if p["played"] != last:
            rank, last = i + 1, p["played"]
        if rank > TOP or len(out) >= TOP_MAX_LINES:
            break
        out.append((rank, p))
    return out


def period_line(r: dict) -> str:
    end_day = r["end"] - timedelta(days=1)
    span = f"{_d(r['start'])} – {_d(end_day, True)}"
    if r["so_far"]:
        span += " (so far)"
    if r["from_record"]:
        span += f"\n   Games are on record from {_d(r['start'], True)} — nothing earlier is counted."
    return "📅 " + span


def text(r: dict, group_name: str) -> str | None:
    """The review as a post, or None when there is nothing to review."""
    n = r["game_count"]
    if not n:
        return None
    title = (f"{r['year']} in review" if r["kind"] == "year"
             else f"{calendar.month_name[r['month']]} {r['year']} in review")
    lines = [f"🎉 {group_name} — {title}", period_line(r), ""]
    avg = r["avg_players"]
    avg_s = str(int(avg)) if avg == int(avg) else str(avg)
    lines.append(f"🏟 Games played: {n}")
    lines.append(f"👥 Different players: {r['players']}")
    lines.append(f"🙋 Average per game: {avg_s} player{'' if avg == 1 else 's'}")
    bg = r["best_game"]
    if bg and n > 1:
        lines.append(f"📈 Biggest game: {bg['players']} players on {bg['day'].strftime('%a')} {_d(bg['day'])}"
                     + (f" — {bg['title']}" if bg["title"] else ""))
    if r["kind"] == "year" and len(r["by_month"]) > 1:
        (y, m), k = max(r["by_month"].items(), key=lambda kv: (kv[1], -kv[0][1]))
        lines.append(f"📆 Busiest month: {calendar.month_name[m]} ({k} games)")
        months = []
        d = date(r["start"].year, r["start"].month, 1)
        last = r["end"] - timedelta(days=1)
        while (d.year, d.month) <= (last.year, last.month):
            months.append(f"{d.strftime('%b')} {r['by_month'].get((d.year, d.month), 0)}")
            d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
        lines.append("📊 Month by month: " + " · ".join(months))
    top = top_players(r)
    if top:
        lines += ["", "🏆 Most games"]
        for rank, p in top:
            pct = round(100 * p["played"] / n)
            lines.append(f"{rank}. {_who(p)} — {p['played']} of {n} ({pct}%)")
    if r["every_game"] and n > 1:
        lines.append(f"💯 Every game: {_names(r['every_game'])}")
    run = r["longest_run"]
    if run["n"] >= 3:
        lines.append(f"🔥 Longest run: {_names(run['names'], 3)} — {run['n']} games in a row")
    since = r.get("late_drops_since")
    if since and since < r["end"]:
        note = f" (recorded from {_d(since, True)})" if since > r["start"] else ""
        lines.append(f"⏱ Late drop-outs: {r['late_drops']}{note}")
    since = r.get("late_arrivals_since")
    if since and since < r["end"]:
        note = f" (marked from {_d(since, True)})" if since > r["start"] else ""
        lines.append(f"🐢 Late arrivals: {r.get('late_arrivals', 0)}{note}")
    lines += ["", "Full stats: /stats · /stats top"]
    return "\n".join(lines)
