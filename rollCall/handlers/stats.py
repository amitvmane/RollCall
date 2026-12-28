"""
/stats command handler — formats stats data from services.stats and services.ghost.

All data queries go through services/stats.py and services/ghost.py.
This module is responsible only for Telegram Markdown formatting.
"""
import asyncio
import logging

import db
from bot_state import bot
from config import ADMINS
from rollcall_manager import manager
from services import ghost as ghost_svc
from services import guest_ids
from services import stats as stats_svc
from services.voting import LATE_DROP_HOURS
from utils.text import split_for_telegram


def _esc(text: str) -> str:
    if not text:
        return text or ""
    for c in ("_", "*", "`", "["):
        text = text.replace(c, f"\\{c}")
    return text


def _pct_str(rate) -> str:
    if rate is None:
        return "—"
    return f"{int(rate)}%" if rate == int(rate) else f"{rate}%"


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] in ["/stats", "/s"])
async def stats_command(message):
    cid = message.chat.id
    text = message.text.strip()
    parts = text.split()

    target_user_id = message.from_user.id
    display_name = message.from_user.first_name or "User"
    target_proxy_name = None
    scope = "me"

    if len(parts) > 1:
        arg = " ".join(parts[1:]).strip()
        lower_arg = arg.lower()

        if lower_arg == "group":
            scope = "group"
        elif lower_arg.split()[0] in ("days", "day", "weekdays"):
            scope = "days"
            window = lower_arg.split()[1:]
            fill_window = None
            if window:
                if not window[0].isdigit() or not 1 <= int(window[0]) <= 3650:
                    await bot.send_message(cid, "Usage: /stats days [number of days] — e.g. /stats days 90")
                    return
                fill_window = int(window[0])
        elif lower_arg == "top":
            scope = "top"
        elif lower_arg.split()[0] in ("year", "month"):
            # The yearly / monthly review the group gets on the 1st, any time.
            scope = "review"
        elif lower_arg in ["ghost", "ghosts", "absent"]:
            scope = "ghost"
        elif lower_arg in ["bot", "global", "all"]:
            if message.from_user.id not in ADMINS:
                await bot.send_message(cid, "⛔ Bot-wide statistics are restricted to bot administrators only.")
                return
            scope = "bot"
        else:
            resolved = stats_svc.resolve_user(cid, arg)
            if resolved is None:
                await bot.send_message(cid, f"Could not find user '{arg}' in ended rollcalls for this chat.")
                return
            kind = resolved[0]
            if kind == "ambiguous":
                count = resolved[1]
                await bot.send_message(
                    cid,
                    f"Found {count} users with the name '{arg}' in this chat. "
                    "Please use the exact Telegram @username to disambiguate.",
                )
                return
            elif kind == "proxy":
                target_proxy_name = resolved[1]
                if guest_ids.nobody(guest_ids.who(cid).person(None, target_proxy_name)):
                    await bot.send_message(cid, guest_ids.NOBODY.format(name=target_proxy_name))
                    return
                display_name = resolved[2]
                scope = "proxy"
            else:
                target_user_id = resolved[1]
                display_name = resolved[2]
                scope = "other"

    try:
        if scope == "review":
            try:
                review = _review_for(cid, lower_arg.split())
            except ValueError as e:
                review = str(e)
            from bot_state import send_long
            await send_long(cid, review)     # plain text: names are never Markdown
            return
        if scope == "group":
            out = _fmt_group_stats(stats_svc.group_stats(cid))
        elif scope == "days":
            out = _fmt_fill_days(stats_svc.fill_by_weekday(cid, fill_window))
        elif scope == "top":
            out = _fmt_leaderboard(stats_svc.leaderboard(cid))
        elif scope == "ghost":
            out = _fmt_ghost_stats(cid)
        elif scope == "bot":
            # Full/near-full table scans across every chat — offloaded off the
            # event loop so this admin-only, rare command doesn't stall
            # Telegram polling/REST/scheduler for its whole duration. Applies
            # to BOTH backends: this used to be SQLite-only because psycopg2's
            # SimpleConnectionPool isn't thread-safe, so Postgres deployments
            # blocked the loop on the slowest query in the app. db.py now uses
            # ThreadedConnectionPool, so both take the same path.
            bot_stats_data = await asyncio.get_running_loop().run_in_executor(
                db._stats_executor, stats_svc.bot_stats
            )
            out = _fmt_bot_stats(bot_stats_data)
        elif scope == "proxy":
            out = _fmt_proxy_stats(stats_svc.proxy_stats(cid, target_proxy_name), display_name)
        else:
            out = _fmt_personal_stats(stats_svc.personal_stats(cid, target_user_id), display_name)

        for piece in split_for_telegram(out):       # a long 👻 board
            await bot.send_message(cid, piece, parse_mode="Markdown")
    except Exception:
        logging.exception("Error in /stats")
        await bot.send_message(cid, "Error while fetching stats, please try again later.")


def _review_for(cid: int, words: list) -> str:
    """/stats year [YYYY] · /stats month [YYYY-MM] — services/review, the
    same text the group gets on the 1st. ValueError = usage to show."""
    from services import review as review_svc
    today = review_svc.today(cid)
    group = (db.get_or_create_chat(cid) or {}).get("group_name") or "This group"
    if words[0] == "year":
        if len(words) > 1 and not (words[1].isdigit() and 2000 <= int(words[1]) <= today.year):
            raise ValueError(f"Usage: /stats year [year] — e.g. /stats year {today.year}")
        year = int(words[1]) if len(words) > 1 else today.year
        r = review_svc.year_review(cid, year, now=today)
        label = str(year)
    else:
        year, month = today.year, today.month
        if len(words) > 1:
            try:
                y, m = (int(x) for x in words[1].split("-")) if "-" in words[1] else (today.year, int(words[1]))
                if not (2000 <= y and 1 <= m <= 12) or (y, m) > (today.year, today.month):
                    raise ValueError
                year, month = y, m
            except ValueError:
                raise ValueError(f"Usage: /stats month [YYYY-MM] — e.g. /stats month {today.year}-{today.month:02d}")
        r = review_svc.month_review(cid, year, month, now=today)
        label = f"{year}-{month:02d}"
    return review_svc.text(r, group) or f"No completed games in {label} yet."


# ── Formatters ────────────────────────────────────────────────────────────────

def _fill_tip(data: dict) -> str:
    """'Sundays at limit 8 fill most reliably — Fridays at limit 10 least often.'"""
    def at(day, limit):
        return f"{day}s" + ("" if data.get("single_limit") or not limit else f" at limit {limit}")
    if not data.get("best"):
        return ""
    tip = f"💡 {at(data['best'], data.get('best_limit'))} fill most reliably"
    if data.get("worst"):
        tip += f" — {at(data['worst'], data.get('worst_limit'))} least often"
    return tip + "."


def _fill_line(w: dict, label: str) -> str:
    n = f"{w['games']} game{'' if w['games'] == 1 else 's'}"
    peak = f"peak {w['peak_signups']}"
    if w["limit"]:
        when = stats_svc.fill_duration(w["median_fill_seconds"])
        return (f"{label} · limit {w['limit']} · {n} · filled {w['filled']} ({w['fill_pct']}%)"
                f" · avg {w['avg_in']:g} · {peak}" + (f" · full {when} after start" if when else ""))
    return f"{label} · no limit · {n} · avg {w['avg_in']:g} IN · {peak}"


def _fmt_fill_days(data: dict) -> str:
    span = f"last {data['days']} days" if data["days"] else "all games"
    head = f"📅 *Which game days fill up* ({span})"
    unknown = data.get("unknown_day") or []
    if not data["weekdays"] and not unknown:
        return head + "\n\nNo completed games yet."
    lines = [head, ""]
    lines += [_fill_line(w, f"*{w['weekday'][:3]}*") for w in data["weekdays"]]
    if data["weekdays"]:
        lines.append("")
    if data.get("by_day_note"):
        lines.append(f"📊 {data['by_day_note']}")
    tip = _fill_tip(data)
    if tip:
        lines.append(tip)
    elif data["weekdays"] and not data["limited_games"]:
        lines.append("💡 No game had a limit, so nothing can fill — an admin can set one with /set\\_limit.")
    if data.get("one_off_note"):
        lines.append(f"➕ {data['one_off_note']}")
    if data.get("dating_note"):
        lines.append(f"ℹ️ {data['dating_note']}")
    if unknown:
        lines += ["", *[_fill_line(w, "❔ *Day unknown*") for w in unknown],
                  f"_{stats_svc.UNKNOWN_DAY_HINT}_"]
    lines += ["", "_Day = when the game was played. Filled = the IN list reached the limit "
                  "(waitlist and late drop-outs count). Peak = most who wanted in, waitlist included. "
                  "Cancelled games don't count._"]
    return "\n".join(lines)


def _answers_line(data: dict) -> str:
    """Final answer per game — adds up to "Voted in" (members and guests)."""
    wait = data.get("total_waitlist_finals") or 0
    return (f"📊 Final answer per game — IN: {data['total_in_votes']}  OUT: {data['total_out_votes']}  "
            f"MAYBE: {data['total_maybe_votes']}" + (f"  WAITLIST: {wait}" if wait else ""))


def _fmt_personal_stats(data: dict, first_name: str) -> str:
    if data["total_sessions_voted"] == 0 and data["sessions_attended"] == 0:
        return f"*Stats for {_esc(first_name)}:*\n\nNo data yet. Participate in a few rollcalls first!"
    ghost_count = data["ghost_count"]
    absent_limit = data["absent_limit"]
    ghost_warn = " ⚠️ (next /in asks for reconfirmation)" if ghost_count >= absent_limit and ghost_count > 0 else ""
    total_rcs = data["total_rollcalls_in_chat"]
    voted = data["total_sessions_voted"]
    attended = data["sessions_attended"]
    return "\n".join([
        f"*Stats for {_esc(first_name)}:*", "",
        f"✅ Played: {attended} of {total_rcs} games ({_pct_str(data['attendance_rate'])})",
        f"🗳 Voted in: {voted} of {total_rcs} games ({_pct_str(data['voting_rate'])})",
        f"👻 Absences on record: {ghost_count} (limit {absent_limit}){ghost_warn}",
        f"⏰ Late drops: {data.get('late_drops', 0)} _(IN → OUT/MAYBE within {LATE_DROP_HOURS}h of game time)_",
        f"🐢 Late arrivals: {data.get('late_arrivals', 0)} _(came after the start — marked after the game)_",
        _answers_line(data),
        f"⏫ Promoted from waitlist: {data['total_waiting_to_in']}", "",
        f"🔥 Current streak: {data['current_streak']} game(s) in a row",
        f"🏆 Best streak: {data['best_streak']} game(s)",
        "",
        "_Played = IN at close and not marked a no-show. Voted in = any answer at close. "
        "Cancelled games don't count._",
    ])


def _fmt_proxy_stats(data: dict, display_name: str) -> str:
    voted = data["total_sessions_voted"]
    if voted == 0:
        return f"*Stats for {_esc(display_name)} (via /sif):*\n\nNo data yet for this proxy."
    ghost_count = data["ghost_count"]
    absent_limit = data["absent_limit"]
    ghost_warn = " ⚠️ (next /sif asks for reconfirmation)" if ghost_count >= absent_limit and ghost_count > 0 else ""
    total_rcs = data["total_rollcalls_in_chat"]
    attended = data["sessions_attended"]
    return "\n".join([
        f"*Stats for {_esc(display_name)} (via /sif):*", "",
        f"✅ Played: {attended} of {total_rcs} games ({_pct_str(data['attendance_rate'])})",
        f"🗳 Voted in: {voted} of {total_rcs} games ({_pct_str(data['voting_rate'])})",
        f"👻 Absences on record: {ghost_count} (limit {absent_limit}){ghost_warn}",
        _answers_line(data),
        "",
        f"🔥 Current streak: {data['current_streak']} game(s) in a row",
        f"🏆 Best streak: {data['best_streak']} game(s)",
    ])


def _fmt_group_stats(data: dict) -> str:
    if data["total_rollcalls"] == 0:
        return "*Group stats:*\n\nNo games played yet."
    total_rcs = data["total_rollcalls"]
    real_slots = data["real_attendance_slots"]
    proxy_slots = data["proxy_attendance_slots"]
    total_slots = data["total_attendance_slots"]
    real_pax = data["real_participants"]
    proxy_pax = data["proxy_participants"]
    lines = [
        "*Group stats:*", "",
        f"📋 Games played: {total_rcs} _(cancelled games not counted)_",
        f"✅ Total turn-outs: {total_slots}",
        f"   • Members: {real_slots}    • Proxies: {proxy_slots}",
        f"📊 Average turn-out per game: {data['avg_attendance']}",
        f"👥 Different people who played: {real_pax + proxy_pax}",
        f"   • Members: {real_pax}    • Proxies: {proxy_pax}",
        "",
        "*Final answer per game*",
        f"🗳 Members — IN: {data['real_vote_in']}  OUT: {data['real_vote_out']}  MAYBE: {data['real_vote_maybe']}",
        f"👤 Proxies — IN: {data['proxy_in']}  OUT: {data['proxy_out']}  MAYBE: {data['proxy_maybe']}",
        f"⏫ Waitlist → IN promotions: {data['waitlist_promotions']}",
    ]
    peak = data.get("vote_peak") or {}
    if peak.get("total_votes"):
        top = peak["top_slots"][0]
        lines += [
            "", f"*When people vote* _(last {peak['days']} days, game's timezone)_",
            f"🕘 Busiest: {top['label']} — {top['votes']} votes ({top['share']}%)",
            f"📅 Busiest day: {peak['busiest_day']}  ·  ⏰ Busiest hour: {peak['busiest_hour_label']}",
        ]
    late = data.get("late_drop_leaderboard") or []
    if late:
        lines += ["", f"*Late drops* _(IN → OUT/MAYBE within {data.get('late_drop_hours', LATE_DROP_HOURS)}h of game time)_"]
        lines += [f"⏰ {_esc(r['name'] or 'Member')} — {r['late_drops']}" for r in late]
    if proxy_pax == 0:
        lines += ["", "_(No proxy members tracked in this chat yet.)_"]
    return "\n".join(lines)


def _fmt_leaderboard(data: dict) -> str:
    entries = data["entries"]
    total_rcs = data["total_rollcalls_in_chat"]
    if not entries:
        return "*Leaderboard:*\n\nNo data yet. Participate in some rollcalls first!"
    lines = [f"*Leaderboard (top {len(entries)} by attendance):*", ""]
    for row in entries:
        attended = row["sessions_attended"]
        voted = row["total_sessions_voted"]
        # Names, never @tags: this list is posted again and again and an @
        # pinged everyone on it. Namesakes come labelled ("Amit (amit_k)").
        if row["kind"] == "proxy":
            name_text = f"{_esc(row['display_name'])} (via /sif)"
        else:
            name_text = _esc(row["display_name"] or row.get("username") or "User")
        if total_rcs > 0:
            lines.append(
                f"{row['rank']}. {name_text} — ✅ {attended}/{total_rcs} ({_pct_str(row['attendance_rate'])})  ·  🗳 {voted}/{total_rcs} ({_pct_str(row['voting_rate'])})"
            )
        else:
            lines.append(f"{row['rank']}. {name_text} — ✅ {attended}  ·  🗳 {voted}")
    return "\n".join(lines)


def _fmt_ghost_stats(cid: int) -> str:
    leaderboard = ghost_svc.ghost_leaderboard(cid)
    limit = manager.get_absent_limit(cid)
    tracking_on = manager.get_ghost_tracking_enabled(cid)
    if not leaderboard:
        return "🏆 No ghosts yet — everyone's been showing up!"
    lines = ["👻 *Ghost Leaderboard*", "─────────────────"]
    for i, entry in enumerate(leaderboard, 1):
        name = f"{entry['name']} (via /sif)" if entry["is_proxy"] else entry["name"]
        count = entry["ghost_count"]
        warning = " ⚠️" if count >= limit else ""
        lines.append(f"{i}. {_esc(name)} — {count} session(s) ghosted{warning}")
    lines += ["", f"Current ghost limit: {limit} session(s)"]
    if not tracking_on:
        lines.append("_(Ghost tracking is currently disabled for this group)_")
    return "\n".join(lines)


# ── Public shims (used by integration tests and external callers) ─────────────

async def build_user_stats_text(chat_id: int, user_id: int, first_name: str) -> str:
    return _fmt_personal_stats(stats_svc.personal_stats(chat_id, user_id), first_name)


async def build_proxy_stats_text(chat_id: int, proxy_name: str, display_name: str) -> str:
    return _fmt_proxy_stats(stats_svc.proxy_stats(chat_id, proxy_name), display_name)


async def build_group_stats_text(chat_id: int) -> str:
    return _fmt_group_stats(stats_svc.group_stats(chat_id))


async def build_leaderboard_text(chat_id: int) -> str:
    return _fmt_leaderboard(stats_svc.leaderboard(chat_id))


async def build_ghost_stats_text(chat_id: int, _mgr=None) -> str:
    return _fmt_ghost_stats(chat_id)


async def resolve_user_for_stats(chat_id: int, arg: str):
    return stats_svc.resolve_user(chat_id, arg)


def _fmt_bot_stats(data: dict) -> str:
    return "\n".join([
        "*🤖 Bot-Wide Statistics*", "",
        "*Groups:*",
        f"🏘️ Total: {data['total_groups']}",
        f"✅ Active (7d): {data['active_groups_7d']}",
        f"✅ Active (30d): {data['active_groups_30d']}", "",
        "*Rollcalls:*",
        f"📋 Total: {data['total_rollcalls']}",
        f"✓ Ended: {data['ended_rollcalls']}",
        f"📈 Last 30d: {data['rollcalls_30d']}", "",
        "*Attendance (final-IN at /erc):*",
        f"✅ Total IN slots: {data['total_attendance_slots']}  ({data['real_attendance_slots']} member + {data['proxy_attendance_slots']} proxy)",
        f"📊 Avg per ended rollcall: {data['avg_attendance_per_rollcall']}", "",
        "*Members:*",
        f"👥 Distinct real users: {data['total_real_users']}",
        f"👤 Distinct proxy names: {data['total_proxy_users']}", "",
        "*Final answers (members, one per completed game):*",
        f"🗳 IN: {data['sum_in_votes']}  OUT: {data['sum_out_votes']}  MAYBE: {data['sum_maybe_votes']}", "",
        f"📝 Templates: {data['total_templates']}",
    ])


# ── /summary — period recap ───────────────────────────────────────────────────

@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/summary")
async def summary_command(message):
    """Recap of the last 7 days (or /summary <days>): sessions, avg attendance, top 3."""
    from bot_state import reply_error
    cid = message.chat.id
    try:
        parts = message.text.split()
        days = 7
        if len(parts) > 1:
            try:
                days = max(1, min(90, int(parts[1])))
            except ValueError:
                pass

        data = stats_svc.period_summary(cid, days=days)

        if not data["session_count"]:
            await bot.send_message(
                cid,
                f"No sessions in the last {days} days. Start one with /src!"
            )
            return

        lines = [f"*📊 Last {days} days*", ""]
        lines.append(f"🏸 Sessions: {data['session_count']}")
        lines.append(f"👥 Avg attendance: {data['avg_attendance']}")
        if data["top_attendees"]:
            lines.append("")
            lines.append("*Top attendees:*")
            medals = ["🥇", "🥈", "🥉"]
            for i, a in enumerate(data["top_attendees"][:3]):
                lines.append(f"{medals[i]} {_esc(a['name'])} — {a['attended']}")
        if data["sessions"]:
            lines.append("")
            lines.append("*Sessions:*")
            for s in data["sessions"][:7]:
                date = s["ended_at"][:10]
                lines.append(f"• {_esc(s['title'] or 'Roll Call')} — {s['in_count']} IN ({date})")

        await bot.send_message(cid, "\n".join(lines), parse_mode="Markdown")
    except Exception as e:
        await reply_error(cid, e)


# ── /export_stats — leaderboard CSV export ────────────────────────────────────
# Same send_document shape as /dues_export (handlers/dues.py) — see
# services.stats.export_stats_csv for the same "return a CSV string, handler
# builds the filename" contract dues_export_csv already established.

@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] in ("/export_stats", "/es"))
async def export_stats_command(message):
    from bot_state import reply_error
    cid = message.chat.id
    try:
        # Open to every member: stats are transparent to the whole group
        # (user decision 2026-11-22) — the same numbers are on /stats and the web.
        import io
        import datetime as _dt
        csv_str = stats_svc.export_stats_csv(cid)
        data_rows = [line for line in csv_str.splitlines() if line.strip()][1:]  # skip header
        if not data_rows:
            await bot.send_message(cid, "No stats data yet.")
            return
        date_str = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
        filename = f"stats_export_{date_str}.csv"
        buf = io.BytesIO(csv_str.encode("utf-8"))
        buf.name = filename
        await bot.send_document(
            cid, buf,
            caption=f"📊 Stats export — {date_str}",
            visible_file_name=filename,
        )
    except Exception as e:
        await reply_error(message, e)
