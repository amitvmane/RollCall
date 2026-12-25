"""
Template handlers: /templates, /set_template, /start_template, /delete_template,
/schedules, /schedule_template, and schedules_toggle_callback.
"""
import asyncio
import html
import logging
import re
from datetime import datetime, timedelta

import pytz
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

from bot_state import (
    bot, _sched_selection, _log_task_exc, _esc_md, guarded, reply_error, safe_edit_text,
    is_chat_admin, can_administer_chat,
)
from exceptions import insufficientPermissions, incorrectParameter, parameterMissing
from functions import admin_rights, weekly_minutes, WEEKDAY_MAP
from rollcall_manager import manager
from services import templates as templates_svc
from utils.text import callback_key, match_callback_name
import money as _money


def _ts() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


# Phone and Mac keyboards turn typed quotes into curly ones by default.
_STRAIGHT_QUOTES = str.maketrans({"“": '"', "”": '"', "„": '"', "‘": "'", "’": "'"})

# key=value, key="two words", key='two words'. An unclosed quote runs up to
# the next key= rather than swallowing the options after it.
_KV_RE = re.compile(r'(\w+)=(?:"([^"]*)"|\'([^\']*)\'|["\']((?:(?!\s\w+=).)*)|(\S+))')


def _straighten_quotes(text: str) -> str:
    return text.translate(_STRAIGHT_QUOTES)


def _key_values(tail: str) -> list[tuple[str, str]]:
    """The key=value options after a command's title. Splitting on spaces
    first cut location="Turf 3" down to "Turf"; a quoted value keeps its
    spaces."""
    return [(m.group(1).lower(), next(g for g in m.groups()[1:] if g is not None).strip())
            for m in _KV_RE.finditer(tail)]


def _extract_expiry_token(parts: list[str]):
    """Scan args for an optional expiry token (6m / 12m / until=YYYY-MM-DD),
    matching the same three choices the web New Rollcall modal offers, and
    return (remaining_parts, expires_at_or_None, error_or_None). expires_at
    is a "YYYY-MM-DD" string; error is a user-facing message if the token
    was present but malformed. Doesn't require a specific position since the
    required args differ in count across daily/weekly/monthly."""
    for i, p in enumerate(parts):
        pl = p.lower()
        if pl in ("6m", "12m"):
            months = 6 if pl == "6m" else 12
            expires = (datetime.now() + timedelta(days=30 * months)).strftime("%Y-%m-%d")
            return parts[:i] + parts[i + 1:], expires, None
        if pl.startswith("until="):
            date_str = p.split("=", 1)[1]
            try:
                datetime.strptime(date_str, "%Y-%m-%d")
            except ValueError:
                return parts, None, f"'{date_str}' is not a valid date. Use until=YYYY-MM-DD."
            return parts[:i] + parts[i + 1:], date_str, None
    return parts, None, None


def _template_from_token(cid: int, token: str):
    """Template a button stands for. Buttons carry a short key, not the name
    (Telegram caps callback_data at 64 bytes; a 50-character name in a
    3-byte script is 150), resolved against this chat's templates."""
    return match_callback_name(token, [t["name"] for t in templates_svc.list_templates(cid)])


@bot.message_handler(func=lambda message: message.text.split(" ")[0].split("@")[0].lower() == "/templates")
@guarded
async def list_templates(message):
    cid = message.chat.id
    if not await admin_rights(message, manager):
        await bot.send_message(cid, "You don't have permission to use this command.")
        return
    templates = templates_svc.list_templates(cid)

    if not templates:
        await bot.send_message(cid, "No templates defined for this chat.")
        return

    lines = []
    for t in templates:
        t_title = t.get("title") or "(no title)"
        sched_enabled = t.get("schedule_enabled")
        sched_day = t.get("schedule_day")
        sched_time = t.get("schedule_time")
        event_day = t.get("event_day")
        event_time = t.get("event_time")
        last_run = t.get("last_scheduled_date")

        recurrence = t.get("recurrence_type") or "weekly"
        if sched_enabled and sched_time and (sched_day or recurrence == "daily"):
            opens = {"daily": "every day", "monthly": f"day {sched_day} of the month"}.get(
                recurrence, (sched_day or "").capitalize())
            sched_info = f"  🗓 Opens {opens} {sched_time}"
            if event_day and event_time:
                sched_info += f" → closes {event_day.capitalize()} {event_time}"
            if last_run:
                sched_info += f"  (last: {last_run})"
        elif event_day and event_time:
            sched_info = f"  📅 Event: {event_day.capitalize()} {event_time}"
        else:
            sched_info = ""

        lines.append(f"- {t['name']}: {t_title}{sched_info}")

    markup = InlineKeyboardMarkup(row_width=1)
    for t in templates:
        name = t.get("name", "")
        markup.add(InlineKeyboardButton(f"🗑 Delete {name}", callback_data=f"tmpldel_ask_{callback_key(name)}"))

    await bot.send_message(cid, "Templates:\n" + "\n".join(lines), reply_markup=markup)


def _fmt_schedule_entry(t: dict) -> str:
    name = t.get("name", "?")
    title = t.get("title") or name
    enabled = bool(t.get("schedule_enabled"))
    sched_day = t.get("schedule_day") or ""
    sched_time = t.get("schedule_time") or ""
    event_day = t.get("event_day") or ""
    event_time = t.get("event_time") or ""
    recurrence = t.get("recurrence_type") or "weekly"
    last_run = t.get("last_scheduled_date")
    expires_at = t.get("schedule_expires_at")

    status = "🟢" if enabled else "🔴"
    paused_tag = "" if enabled else "  <i>(paused)</i>"

    # "Opens"/"closes" are two unrelated things (when the template
    # auto-fires vs. when this game happens and voting closes) that used to
    # be stitched together as a bare "X → Y" — easily misread as a single
    # time range. Label each half explicitly, and fold the recurrence into
    # "Opens" since only the opening actually recurs.
    rec_label = {"daily": "daily", "weekly": "weekly", "biweekly": "every 2 weeks", "monthly": "monthly"}.get(recurrence, recurrence)
    if recurrence == "monthly":
        opens = f"day {html.escape(sched_day)} at {html.escape(sched_time)}"
    elif recurrence == "daily":
        opens = f"every day at {html.escape(sched_time)}"
    else:
        opens = f"{html.escape(sched_day.capitalize())} {html.escape(sched_time)}"
    timing = f"Opens {opens} ({rec_label})"

    if event_day and event_time:
        if recurrence == "monthly":
            closes = f"day {html.escape(event_day)} at {html.escape(event_time)}"
        else:
            closes = f"{html.escape(event_day.capitalize())} {html.escape(event_time)}"
        timing += f" → closes {closes}"

    last = f"last run: {html.escape(last_run)}" if last_run else "never run"
    expiry = f"  ·  until {html.escape(expires_at)}" if expires_at else ""
    return (
        f"{status} <b>{html.escape(title)}</b> <code>[{html.escape(name)}]</code>{paused_tag}\n"
        f"   {timing}  ·  {last}{expiry}"
    )


def _build_schedules_keyboard(templates: list, cid: int) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=1)
    selected = _sched_selection.get(cid, set())

    for t in templates:
        name = t.get("name", "")
        title = t.get("title") or name
        status = "🟢" if t.get("schedule_enabled") else "🔴"
        check = "☑️" if name in selected else "⬜"
        markup.add(InlineKeyboardButton(
            f"{check} {status}  {title}",
            callback_data=f"sched_sel_{callback_key(name)}"
        ))

    if selected:
        markup.row(
            InlineKeyboardButton("⏸ Pause Selected", callback_data="sched_apply_off"),
            InlineKeyboardButton("▶️ Resume Selected", callback_data="sched_apply_on"),
        )

    all_names = {t.get("name", "") for t in templates}
    if selected >= all_names:
        markup.row(InlineKeyboardButton("☐ Clear selection", callback_data="sched_selclear"))
    else:
        markup.row(InlineKeyboardButton("✅ Select all", callback_data="sched_selall"))

    return markup


def _fmt_pending_once_entry(p: dict) -> str:
    """One-off entries created via the web New Rollcall modal's Schedule ->
    Once path — a scheduled_rollcalls row, not a recurring template, so it
    has no pause/resume toggle and no repeat concept, just a single exact
    fire time."""
    title = p.get("display_title") or p.get("title")
    when = str(p.get("scheduled_at") or "")
    meta = " · ".join(filter(None, [
        p.get("location"),
        f"{_money.symbol(p.get('chat_id'))}{p['fee']}" if p.get("fee") else None,
        f"cap {p['limit']}" if p.get("limit") else None,
    ]))
    meta_line = f"\n   {html.escape(meta)}" if meta else ""
    return f"🕐 <b>{html.escape(title)}</b>\n   Fires once at {html.escape(when)}{meta_line}"


def _add_once_cancel_buttons(markup: InlineKeyboardMarkup, pending_once: list) -> InlineKeyboardMarkup:
    """One cancel button per pending one-off. The callback carries the row's
    database id, never its position — a list shown an hour ago must still
    cancel the one it named even if an earlier one has fired since."""
    for p in pending_once:
        title = p.get("display_title") or p.get("title") or ""
        markup.row(InlineKeyboardButton(f"🗑 Cancel {title[:40]}",
                                        callback_data=f"oncecancel_ask_{p['id']}"))
    return markup


def _scheduled_templates(cid: int) -> list:
    """Templates with a schedule set, on or paused (a daily one has no day)."""
    return [t for t in templates_svc.list_templates(cid)
            if t.get("schedule_time") and (t.get("schedule_day") or t.get("recurrence_type") == "daily")]


async def _send_schedules(cid: int, edit_msg_id: int = None):
    scheduled = _scheduled_templates(cid)
    pending_once = templates_svc.list_pending_once(cid)

    if not scheduled and not pending_once:
        text = "📅 No scheduled templates yet.\nUse /schedule_template to set up auto-start."
        if edit_msg_id:
            try:
                await bot.edit_message_text(text, cid, edit_msg_id)
            except Exception as e:
                if "message is not modified" not in str(e).lower():
                    logging.warning("Schedules panel edit failed (chat=%s msg=%s): %s", cid, edit_msg_id, e)
        else:
            await bot.send_message(cid, text)
        return

    sections = []
    if scheduled:
        active = sum(1 for t in scheduled if t.get("schedule_enabled"))
        selected_count = len(_sched_selection.get(cid, set()))
        sel_hint = f"  ·  <i>{selected_count} selected</i>" if selected_count else ""
        header = f"<b>📅 Scheduled Templates</b>  ({active} active / {len(scheduled)} total{sel_hint})\n"
        body = "\n\n".join([_fmt_schedule_entry(t) for t in scheduled])
        sections.append(f"{header}\n{body}")
    if pending_once:
        header = f"<b>🕐 One-time (upcoming)</b>  ({len(pending_once)} pending)\n"
        body = "\n\n".join([_fmt_pending_once_entry(p) for p in pending_once])
        sections.append(f"{header}\n{body}")
    text = "\n\n".join(sections)
    markup = _build_schedules_keyboard(scheduled, cid) if scheduled else None
    if pending_once:
        markup = _add_once_cancel_buttons(markup or InlineKeyboardMarkup(), pending_once)

    if edit_msg_id:
        try:
            await bot.edit_message_text(text, cid, edit_msg_id, parse_mode="HTML", reply_markup=markup)
        except Exception as e:
            if "message is not modified" not in str(e):
                raise
    else:
        await bot.send_message(cid, text, parse_mode="HTML", reply_markup=markup)


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/schedules")
async def schedules_command(message):
    cid = message.chat.id
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")
        await _send_schedules(cid)
    except (insufficientPermissions,) as e:
        await reply_error(cid, e)
    except Exception:
        logging.exception("Error in /schedules")
        await bot.send_message(cid, "Error fetching schedule info.")


def _untimed_open_rollcalls(cid: int, tz) -> list:
    """Calendar lines for open rollcalls with no upcoming time — they have
    no place in the dated list, but "is it on, and when?" still needs an
    answer (what /when used to say)."""
    now = datetime.now(tz)
    lines = []
    for idx, rc in enumerate(manager.get_rollcalls(cid)):
        fd = getattr(rc, "finalizeDate", None)
        if fd is not None and fd.tzinfo is None:
            fd = tz.localize(fd)
        if fd is not None and fd >= now:
            continue
        label = html.escape(rc.title or "Rollcall")
        if fd is None:
            lines.append(f"📋 {label} (ID: {idx + 1}) — open, no time set (/srt)")
        else:
            lines.append(f"📋 {label} (ID: {idx + 1}) — open, time passed "
                         f"({fd.astimezone(tz).strftime('%a %d %b %H:%M')})")
    return lines


def _fmt_calendar_entry(ev: dict, tz) -> str:
    icon = {"closes": "🏁", "starts": "🆕", "recurs": "🔁"}.get(ev["kind"], "📅")
    verb = {"closes": "closes", "starts": "starts", "recurs": "next"}.get(ev["kind"], "")
    when = ev["when"].astimezone(tz)
    today = datetime.now(tz).date()
    if when.date() == today:
        day_label = "Today"
    elif when.date() == today + timedelta(days=1):
        day_label = "Tomorrow"
    else:
        day_label = when.strftime("%a %d %b")
    return f"{icon} {html.escape(ev['label'])} — {verb} {day_label} {when.strftime('%H:%M')}"


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower()
                     in ("/calendar", "/cal", "/when", "/w"))
async def calendar_command(message):
    """List upcoming events for this chat: active rollcalls closing,
    pending one-time scheduled rollcalls, and recurring templates' next
    occurrence — one merged, chronological view. Visible to everyone
    (read-only), unlike the admin-only /schedules it draws on.

    Also answers /when and /w, which this replaced in 11.0: /when only ever
    showed one open rollcall's time, which is the "closes" line here. Open
    rollcalls with no upcoming time are listed after the dated ones, so
    "no time set yet" is still answered too."""
    cid = message.chat.id
    try:
        chat = manager.get_chat(cid)
        tzname = chat.get("timezone", "Asia/Kolkata")
        try:
            tz = pytz.timezone(tzname)
        except Exception:
            tz = pytz.timezone("Asia/Kolkata")

        events = templates_svc.upcoming_events(cid)
        untimed = _untimed_open_rollcalls(cid, tz)
        if not events and not untimed:
            await bot.send_message(
                cid,
                "📅 Nothing scheduled yet.\n"
                "Start one with /src, or set up a recurring one with "
                "/src <title> repeat=weekly.",
            )
            return

        lines = [_fmt_calendar_entry(ev, tz) for ev in events] + untimed
        text = "<b>📅 Coming up</b>\n\n" + "\n".join(lines)
        await bot.send_message(cid, text, parse_mode="HTML")
    except Exception:
        logging.exception("Error in /calendar")
        await bot.send_message(cid, "Error fetching upcoming events.")


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/schedule_template")
async def schedule_template_cmd(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")

        cid = message.chat.id
        parts = message.text.strip().split()
        parts, expires_at, expiry_err = _extract_expiry_token(parts)
        if expiry_err:
            await bot.send_message(cid, expiry_err)
            return

        if len(parts) < 2:
            await bot.send_message(
                cid,
                "Usage:\n"
                "/schedule_template <name> <weekday> <HH:MM>           — weekly auto-start\n"
                "/schedule_template <name> <weekday> <HH:MM> biweekly  — every 2 weeks\n"
                "/schedule_template <name> monthly <day> <HH:MM>       — monthly on day N\n"
                "/schedule_template <name> daily <HH:MM>               — every day\n"
                "/schedule_template <name> off                          — disable\n"
                "/schedule_template <name>                              — show current schedule\n\n"
                "Add 6m / 12m / until=YYYY-MM-DD anywhere to set when the schedule "
                "auto-disables (defaults to 1 year out if omitted).\n\n"
                "Examples:\n"
                "/schedule_template sunday_game friday 09:00\n"
                "/schedule_template sunday_game friday 09:00 biweekly\n"
                "/schedule_template sunday_game monthly 15 09:00\n"
                "/schedule_template sunday_game daily 09:00 6m"
            )
            return

        name = parts[1]
        try:
            tmpl = templates_svc.get_one_template(cid, name)
        except (incorrectParameter, parameterMissing):
            await bot.send_message(cid, f"Template '{name}' not found. Use /templates to list available templates.")
            return

        if len(parts) == 2:
            sched_enabled = tmpl.get("schedule_enabled")
            sched_day = tmpl.get("schedule_day")
            sched_time = tmpl.get("schedule_time")
            event_day = tmpl.get("event_day")
            event_time = tmpl.get("event_time")
            last_run = tmpl.get("last_scheduled_date")
            recurrence_type = tmpl.get("recurrence_type") or "weekly"
            sched_expires = tmpl.get("schedule_expires_at")
            if sched_enabled and sched_time and (sched_day or recurrence_type == "daily"):
                recurrence_label = {"daily": "daily", "weekly": "weekly", "biweekly": "every 2 weeks", "monthly": "monthly"}.get(recurrence_type, recurrence_type)
                if recurrence_type == "monthly":
                    opens_str = f"day {sched_day} of each month at {sched_time}"
                elif recurrence_type == "daily":
                    opens_str = f"every day at {sched_time}"
                else:
                    opens_str = f"{sched_day.capitalize()} {sched_time} ({recurrence_label})"
                status = f"🗓 *{_esc_md(name)}* schedule: 🟢 enabled\nOpens: {opens_str}\n"
                if event_day and event_time:
                    status += f"Closes: {event_day.capitalize()} {event_time}\n"
                if sched_expires:
                    status += f"Auto-disables after: {sched_expires}\n"
                if last_run:
                    status += f"Last auto-started: {last_run}"
            else:
                status = f"🗓 *{_esc_md(name)}* schedule: 🔴 disabled"
            await bot.send_message(cid, status, parse_mode="Markdown")
            return

        if parts[2].lower() == "off":
            try:
                templates_svc.disable_schedule(cid, name, message.from_user.id, message.from_user.first_name)
                await bot.send_message(cid, f"🔴 Schedule disabled for template '{name}'.")
            except (incorrectParameter, parameterMissing):
                raise                       # says what to change
            except Exception:
                logging.exception("[schedule_template] disable failed (chat %s)", cid)
                await bot.send_message(cid, f"Failed to update template '{name}'.")
            return

        if len(parts) < 4:
            await bot.send_message(
                cid,
                "To enable scheduling provide a weekday and time.\n"
                "Example: /schedule_template sunday_game friday 09:00\n"
                "         /schedule_template sunday_game monthly 15 09:00"
            )
            return

        recurrence_type = "weekly"
        sched_day = parts[2].lower()

        if sched_day == "monthly":
            if len(parts) < 5:
                await bot.send_message(cid, "For monthly scheduling: /schedule_template <name> monthly <day_number> <HH:MM>\nExample: /schedule_template sunday_game monthly 15 09:00")
                return
            try:
                day_num = int(parts[3])
                if not 1 <= day_num <= 31:
                    raise ValueError
            except ValueError:
                await bot.send_message(cid, f"'{parts[3]}' is not a valid day number (1–31).")
                return
            sched_day = str(day_num)
            sched_time = parts[4]
            recurrence_type = "monthly"
        elif sched_day == "daily":
            sched_time = parts[3]
            recurrence_type = "daily"
            sched_day = None
        else:
            sched_time = parts[3]
            if len(parts) > 4 and parts[4].lower() == "biweekly":
                recurrence_type = "biweekly"

            if sched_day not in WEEKDAY_MAP:
                await bot.send_message(
                    cid,
                    f"'{sched_day}' is not a valid weekday.\n"
                    "Use: monday, tuesday, wednesday, thursday, friday, saturday, sunday"
                )
                return

        try:
            sh, sm = map(int, sched_time.split(":"))
            if not (0 <= sh < 24 and 0 <= sm < 60):
                raise ValueError
        except ValueError:
            await bot.send_message(cid, f"'{sched_time}' is not a valid time. Use HH:MM (e.g. 09:00).")
            return

        event_day = tmpl.get("event_day")
        event_time = tmpl.get("event_time")

        if recurrence_type in ("weekly", "biweekly") and event_day and event_time:
            sched_mins = weekly_minutes(sched_day, sched_time)
            event_mins = weekly_minutes(event_day, event_time)
            if sched_mins is None or event_mins is None:
                await bot.send_message(cid, "Could not validate schedule vs event time. Check day/time formats.")
                return
            if sched_mins >= event_mins:
                await bot.send_message(
                    cid,
                    f"Schedule time ({sched_day.capitalize()} {sched_time}) must be "
                    f"before event time ({event_day.capitalize()} {event_time}) in the weekly cycle."
                )
                return

        try:
            updated = templates_svc.set_schedule(
                cid, name, message.from_user.id, message.from_user.first_name,
                recurrence_type=recurrence_type,
                schedule_day=sched_day if recurrence_type != "monthly" else None,
                schedule_time=sched_time,
                monthly_day=day_num if recurrence_type == "monthly" else None,
                expires_at=expires_at,
            )
            recurrence_label = {"daily": "daily", "weekly": "weekly", "biweekly": "every 2 weeks", "monthly": "monthly"}.get(recurrence_type, recurrence_type)
            if recurrence_type == "monthly":
                opens_str = f"day {sched_day} of each month at {sched_time}"
            elif recurrence_type == "daily":
                opens_str = f"every day at {sched_time}"
            else:
                opens_str = f"{sched_day.capitalize()} at {sched_time} ({recurrence_label})"
            closes_str = f"\nCloses: {event_day.capitalize()} at {event_time}" if event_day and event_time else ""
            expires_str = f"\nAuto-disables after: {updated.get('schedule_expires_at')}"
            await bot.send_message(
                cid,
                f"🟢 Schedule set for template *{_esc_md(name)}*:\n"
                f"Opens: {opens_str}{closes_str}{expires_str}",
                parse_mode="Markdown"
            )
        except (incorrectParameter, parameterMissing):
            raise                           # says what to change
        except Exception:
            logging.exception("[schedule_template] save failed (chat %s)", cid)
            await bot.send_message(cid, f"Failed to save schedule for '{name}'.")

    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.split(" ")[0].split("@")[0].lower() == "/start_template")
async def start_template(message):
    cid = message.chat.id
    if not await admin_rights(message, manager):
        await bot.send_message(cid, "You don't have permission to use this command.")
        return
    parts = message.text.split(None, 2)   # any spacing: a double space isn't a name

    if len(parts) < 2:
        await bot.send_message(
            cid,
            "Usage:\n"
            "/start_template template_name [optional extra title]\n"
            'Example: /start_template sunday "With guests"'
        )
        return

    template_name = parts[1]
    extra = parts[2].strip() if len(parts) > 2 else ""

    try:
        async with manager.get_chat_write_lock(cid):
            result = await templates_svc.start_template(
                cid, template_name,
                message.from_user.id, message.from_user.first_name,
                extra_title=extra or None,
            )
    except Exception as e:
        await reply_error(message, e)
        return

    from handlers.lifecycle import show_panel_for_rollcall, post_setup_note
    await show_panel_for_rollcall(cid, result["number"])
    await post_setup_note(cid, result["number"])
    # Reminder/auto-close loop: started by templates_svc.start_template.


@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/set_template")
async def set_template(message):
    try:
        cid = message.chat.id

        if await admin_rights(message, manager) is False:
            await bot.send_message(cid, "Only an admin can do that.")
            return

        msg = message.text.strip()
        msg = msg.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")

        parts = msg.split(None, 2)
        if len(parts) < 2:
            await bot.send_message(
                cid,
                "Format:\n"
                "/set_template name \"Title\" [limit=N] [location=Place] [fee=\"Amount\"] "
                "[offset_days=D] [offset_hours=H] [offset_minutes=M] [event_day=weekday] [event_time=HH:MM]"
            )
            return

        name = parts[1]

        if len(name) > 50:
            await bot.send_message(cid, f"⚠️ Template name is too long (max 50 characters). Got {len(name)}.")
            return

        title = None
        tail = ""

        if len(parts) == 2:
            tail = ""
        else:
            tail = _straighten_quotes(parts[2].strip())

        try:
            existing = templates_svc.get_one_template(cid, name)
        except Exception:
            existing = {}

        # Reserved for /schedule_once's internal one-off templates — those
        # get deleted the moment they fire, so a human-typed template
        # sharing the prefix would silently vanish. Only guarded on create:
        # an existing row (however it got its name) stays editable.
        if not existing and templates_svc.is_reserved_once_template_name(name):
            await bot.send_message(
                cid,
                f"⚠️ Template names can't start with '{templates_svc.ONCE_TEMPLATE_PREFIX}' "
                "— that prefix is reserved for one-off schedules (/schedule_once).",
            )
            return
        title       = existing.get('title')
        inlistlimit = existing.get('limit')
        location    = existing.get('location')
        eventfee    = existing.get('fee')
        offsetdays  = existing.get('offset_days')
        offsethours = existing.get('offset_hours')
        offsetminutes = existing.get('offset_minutes')
        event_day   = existing.get('event_day')
        event_time  = existing.get('event_time')

        if tail.startswith('"'):
            end_quote = tail.find('"', 1)
            if end_quote != -1:
                title = tail[1:end_quote]
                tail = tail[end_quote + 1:].strip()
            else:
                title = tail[1:]
                tail = ""
        else:
            first_space = tail.find(" ")
            first_token = tail[:first_space] if first_space > 0 else tail
            if tail and '=' not in first_token:
                title = first_token
                tail = tail[first_space + 1:].strip() if first_space > 0 else ""

        bad_values = []
        for key, val in _key_values(tail):

            def _try_int(field_name, current):
                try:
                    return int(val)
                except ValueError:
                    bad_values.append(f"{field_name}={val!r}")
                    return current

            if key == "limit":
                inlistlimit = _try_int("limit", inlistlimit)
            elif key == "location":
                location = val
            elif key == "fee":
                eventfee = val
            elif key == "offset_days":
                offsetdays = _try_int("offset_days", offsetdays)
            elif key == "offset_hours":
                offsethours = _try_int("offset_hours", offsethours)
            elif key == "offset_minutes":
                offsetminutes = _try_int("offset_minutes", offsetminutes)
            elif key == "event_day":
                event_day = val.lower()
            elif key == "event_time":
                event_time = val

        if bad_values:
            await bot.send_message(
                cid,
                f"⚠️ Ignored non-integer value(s): {', '.join(bad_values)}. Existing values preserved.",
            )

        try:
            templates_svc.upsert_template(
                cid, name, message.from_user.id, message.from_user.first_name,
                title=title, limit=inlistlimit, location=location, fee=eventfee,
                offset_days=offsetdays, offset_hours=offsethours, offset_minutes=offsetminutes,
                event_day=event_day, event_time=event_time,
            )
            if not manager.get_shh_mode(cid):
                await bot.send_message(
                    cid,
                    f"Template '{name}' saved for this chat.\n"
                    f"Title: {title or 'none'}\n"
                    f"Limit: {inlistlimit if inlistlimit is not None else 'none'}\n"
                    f"Location: {location or 'none'}\n"
                    f"Fee: {eventfee or 'none'}\n"
                    f"Offsets: days={offsetdays}, hours={offsethours}, minutes={offsetminutes}\n"
                    f"Event_Day={event_day}, Event_Time={event_time}"
                )
        except (incorrectParameter, parameterMissing):
            raise                           # says what to change
        except Exception:
            logging.exception("[set_template] save failed (chat %s)", cid)
            await bot.send_message(cid, "Failed to save template. Please try again.")

    except Exception as e:
        from bot_state import _USER_FACING_EXCEPTIONS
        if not isinstance(e, _USER_FACING_EXCEPTIONS):
            logging.exception("[set_template] Unexpected error")
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.split(" ")[0].split("@")[0].lower() == "/schedule_once")
async def schedule_once_command(message):
    """One-off auto-start with NO permanent template required.

    /schedule_once <weekday> <HH:MM> "<Title>" [limit=N] [location=Place]
                   [fee=Amount] [event_day=weekday] [event_time=HH:MM]
                   [save_as_template=name]

    <weekday> <HH:MM> is WHEN THIS OPENS (the next occurrence — "tuesday
    09:00" always means the coming Tuesday, never last week's). event_day/
    event_time, if given, is when it auto-closes — resolved the same way, at
    fire time, so "opens tuesday, closes friday" needs nothing special: by
    the time it opens on Tuesday, "next Friday" is correctly this Friday.

    A template is still created under the hood (see services/templates.py's
    module note on why), but it stays invisible and gets cleaned up the
    moment it fires UNLESS save_as_template=name is given, in which case a
    real, reusable template is kept under that name — the same choice /src's
    immediate-start path already offers via its own save_as_template.
    """
    try:
        cid = message.chat.id
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")

        msg = message.text.strip()
        msg = msg.replace("\u201c", '"').replace("\u201d", '"').replace("\u2018", "'").replace("\u2019", "'")
        parts = msg.split(None, 3)

        usage = (
            "Usage:\n"
            '/schedule_once <weekday> <HH:MM> "<Title>" [limit=N] [location=Place] '
            "[fee=Amount] [event_day=weekday] [event_time=HH:MM] [save_as_template=name]\n\n"
            "<weekday> <HH:MM> is when it OPENS (next occurrence of that weekday).\n"
            "event_day/event_time (optional) is when it auto-closes.\n"
            "save_as_template (optional) keeps a reusable template under that name — "
            "omit it and nothing is left behind once this fires.\n\n"
            "Example — a holiday-shifted Friday game, scheduled from Tuesday:\n"
            '/schedule_once tuesday 09:00 "Friday Football" location=GroundZero '
            "fee=200 limit=16 event_day=friday event_time=07:00"
        )
        if len(parts) < 4:
            await bot.send_message(cid, usage)
            return

        fire_weekday, fire_time = parts[1], parts[2]
        tail = _straighten_quotes(parts[3].strip())

        title = None
        if tail.startswith('"'):
            end_quote = tail.find('"', 1)
            if end_quote != -1:
                title = tail[1:end_quote]
                tail = tail[end_quote + 1:].strip()
            else:
                title = tail[1:]
                tail = ""
        else:
            first_space = tail.find(" ")
            first_token = tail[:first_space] if first_space > 0 else tail
            if tail and "=" not in first_token:
                title = first_token
                tail = tail[first_space + 1:].strip() if first_space > 0 else ""

        if not title:
            await bot.send_message(cid, usage)
            return

        limit = location = fee = event_day = event_time = save_as_template = None
        bad_values = []
        for key, val in _key_values(tail):
            if key == "limit":
                try:
                    limit = int(val)
                except ValueError:
                    bad_values.append(f"limit={val!r}")
            elif key == "location":
                location = val
            elif key == "fee":
                fee = val
            elif key == "event_day":
                event_day = val.lower()
            elif key == "event_time":
                event_time = val
            elif key == "save_as_template":
                save_as_template = val

        # A quoted value can now hold spaces, but every other template
        # command reads the name as one word — it could never be started
        # or deleted from Telegram.
        if save_as_template and any(c.isspace() for c in save_as_template):
            await bot.send_message(cid, "⚠️ Template names can't contain spaces — try "
                                        f"save_as_template={'_'.join(save_as_template.split())}")
            return

        if bad_values:
            await bot.send_message(cid, f"⚠️ Ignored non-integer value(s): {', '.join(bad_values)}.")

        fire_at_iso = templates_svc.resolve_next_weekday_utc_iso(cid, fire_weekday, fire_time)
        result = templates_svc.schedule_once(
            cid,
            fire_at_iso=fire_at_iso,
            title=title,
            admin_user_id=message.from_user.id,
            admin_name=message.from_user.first_name,
            limit=limit, location=location, fee=fee,
            event_day=event_day, event_time=event_time,
            save_as_template=save_as_template,
        )

        chat = manager.get_chat(cid)
        tzname = chat.get("timezone", "Asia/Kolkata")
        try:
            local_when = datetime.fromisoformat(fire_at_iso.replace("Z", "+00:00")) \
                .astimezone(pytz.timezone(tzname))
            when_str = local_when.strftime("%A, %d %b at %H:%M %Z")
        except Exception:
            when_str = fire_at_iso

        lines = [f"📅 *{_esc_md(title)}* will open on {when_str}."]
        if event_day and event_time:
            lines.append(f"Auto-closes: {event_day.capitalize()} {event_time}.")
        if result["persistent"]:
            lines.append(f"Saved as reusable template *{_esc_md(result['template_name'])}* "
                         f"— /start\\_template {_esc_md(result['template_name'])} to reuse it later.")
        else:
            lines.append("This is a one-off — nothing left in /templates once it fires.")
        await bot.send_message(cid, "\n".join(lines), parse_mode="Markdown")

    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.split(" ")[0].split("@")[0].lower() == "/delete_template")
async def delete_template_command(message):
    cid = message.chat.id

    if await admin_rights(message, manager) is False:
        await bot.send_message(cid, "You don't have permissions to use this command :(")
        return

    parts = message.text.split(" ", 1)
    if len(parts) < 2 or not parts[1].strip():
        await bot.send_message(cid, "Usage:\n/delete_template name\nExample: /delete_template sunday")
        return

    name = parts[1].strip()
    try:
        templates_svc.delete_one_template(cid, name, message.from_user.id, message.from_user.first_name)
        if not manager.get_shh_mode(cid):
            await bot.send_message(cid, f"Template '{name}' deleted.")
    except (incorrectParameter, parameterMissing) as e:
        await reply_error(message, e)


@bot.callback_query_handler(func=lambda call: call.data and (
    call.data.startswith("sched_sel_")
    or call.data.startswith("sched_apply_")
    or call.data in ("sched_selall", "sched_selclear")
))
async def schedules_toggle_callback(call):
    try:
        cid = call.message.chat.id
        data = call.data

        # /schedules is admin-gated, but the panel it posts sits in the group
        # where every member can tap it — so the buttons need the same gate,
        # or any member could pause every recurring rollcall. Selection too:
        # the selection set is per-chat, so a member toggling it would change
        # what an admin's next Pause/Resume applies to.
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(
                call.id, "⛔ Only admins can change schedules", show_alert=True,
            )
            return

        if data.startswith("sched_sel_"):
            name = _template_from_token(cid, data[len("sched_sel_"):])
            if name is None:
                await bot.answer_callback_query(call.id, "That template no longer exists.")
                await _send_schedules(cid, edit_msg_id=call.message.message_id)
                return
            sel = _sched_selection.setdefault(cid, set())
            if name in sel:
                sel.discard(name)
                await bot.answer_callback_query(call.id, "⬜ Deselected")
            else:
                sel.add(name)
                await bot.answer_callback_query(call.id, "☑️ Selected")
            await _send_schedules(cid, edit_msg_id=call.message.message_id)
            return

        if data == "sched_selall":
            _sched_selection[cid] = {t.get("name", "") for t in _scheduled_templates(cid)}
            await bot.answer_callback_query(call.id, "✅ All selected")
            await _send_schedules(cid, edit_msg_id=call.message.message_id)
            return

        if data == "sched_selclear":
            _sched_selection.pop(cid, None)
            await bot.answer_callback_query(call.id, "☐ Selection cleared")
            await _send_schedules(cid, edit_msg_id=call.message.message_id)
            return

        if data in ("sched_apply_on", "sched_apply_off"):
            sel = _sched_selection.pop(cid, set())
            if not sel:
                await bot.answer_callback_query(call.id, "Nothing selected")
                return
            uid = call.from_user.id
            fname = call.from_user.first_name

            def _toggle(name):
                try:
                    if data == "sched_apply_on":
                        templates_svc.enable_schedule(cid, name, uid, fname)
                    else:
                        templates_svc.disable_schedule(cid, name, uid, fname)
                    return True
                except Exception:
                    return False

            done = sum(1 for name in sel if _toggle(name))
            verb = "▶️ Resumed" if data == "sched_apply_on" else "⏸ Paused"
            await bot.answer_callback_query(call.id, f"{verb} {done} template(s)")
            await _send_schedules(cid, edit_msg_id=call.message.message_id)
            return

    except Exception as e:
        err_str = str(e)
        if "query is too old" in err_str or "query ID is invalid" in err_str:
            logging.warning(f"[{_ts()}] Stale schedule toggle callback ignored")
            return
        logging.exception("Error in schedules_toggle_callback")
        try:
            await bot.answer_callback_query(call.id, "Error updating schedule")
        except Exception:
            pass  # already logged above; nothing more useful to do if even the alert fails


# ── Cancel a pending one-off (/cancel_once, and the buttons in /schedules) ───

@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/cancel_once")
async def cancel_once_command(message):
    """Telegram's way to cancel a /schedule_once one-off before it fires —
    the web page could, the bot couldn't. Lists what's pending with a cancel
    button each; the cleanup itself is cancel_pending_once, shared with web."""
    cid = message.chat.id
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")
        pending = templates_svc.list_pending_once(cid)
        if not pending:
            await bot.send_message(cid, "Nothing is scheduled to open once. (/schedule_once sets one up.)")
            return
        body = "\n\n".join(_fmt_pending_once_entry(p) for p in pending)
        await bot.send_message(
            cid, f"<b>🕐 Pending one-time rollcalls</b>\n\n{body}\n\nTap one to cancel it.",
            parse_mode="HTML", reply_markup=_add_once_cancel_buttons(InlineKeyboardMarkup(), pending))
    except Exception as e:
        await reply_error(message, e)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("oncecancel_"))
async def cancel_once_callback(call):
    try:
        cid = call.message.chat.id
        data = call.data

        # Same gate as the template-delete buttons below.
        if manager.get_admin_rights(cid):
            member = await bot.get_chat_member(cid, call.from_user.id)
            if member.status not in ("administrator", "creator"):
                await bot.answer_callback_query(call.id, "⛔ Only admins can cancel scheduled rollcalls",
                                                show_alert=True)
                return

        if data.startswith("oncecancel_ask_"):
            item_id = int(data[len("oncecancel_ask_"):])
            row = next((p for p in templates_svc.list_pending_once(cid) if p["id"] == item_id), None)
            if row is None:
                await bot.answer_callback_query(call.id, "Already fired or cancelled.", show_alert=True)
                return
            title = row.get("display_title") or row.get("title")
            confirm = InlineKeyboardMarkup(row_width=2)
            confirm.add(
                InlineKeyboardButton("✅ Yes, cancel it", callback_data=f"oncecancel_yes_{item_id}"),
                InlineKeyboardButton("↩️ Keep it", callback_data="oncecancel_no"),
            )
            await bot.answer_callback_query(call.id)
            await bot.send_message(cid, f'Cancel the scheduled rollcall "{title}"? It will not open.',
                                   reply_markup=confirm)
            return

        if data == "oncecancel_no":
            await bot.answer_callback_query(call.id, "Kept")
            await safe_edit_text(cid, call.message.message_id, "↩️ Kept — it will still open as scheduled.")
            return

        if data.startswith("oncecancel_yes_"):
            item_id = int(data[len("oncecancel_yes_"):])
            cancelled = templates_svc.cancel_pending_once(cid, item_id)
            if cancelled is None:
                await bot.answer_callback_query(call.id, "Already fired or cancelled.", show_alert=True)
                await safe_edit_text(cid, call.message.message_id, "Nothing to cancel — it already fired or was cancelled.")
                return
            await bot.answer_callback_query(call.id, "🗑 Cancelled")
            # Edit the confirm prompt into the announcement, so the group sees
            # who cancelled what, same as the web path's event message.
            text = (f'🗑 Scheduled rollcall "{cancelled["display_title"]}" cancelled '
                    f'by {call.from_user.first_name}')
            if not await safe_edit_text(cid, call.message.message_id, text):
                await bot.send_message(cid, text)
            return

    except Exception as e:
        err_str = str(e)
        if "query is too old" in err_str or "query ID is invalid" in err_str:
            logging.warning(f"[{_ts()}] Stale one-off cancel callback ignored")
            return
        logging.exception("Error in cancel_once_callback")
        try:
            await bot.answer_callback_query(call.id, "Error cancelling scheduled rollcall")
        except Exception:
            pass


# ── Template delete (inline, from /templates) ─────────────────────────────────

@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("tmpldel_"))
async def template_delete_callback(call):
    try:
        cid = call.message.chat.id
        data = call.data

        # Same admin-gate pattern as ghost.py's ghost_ callbacks: only
        # enforced when the group's restricted admin mode is on, matching
        # admin_rights()'s default-open behavior.
        if manager.get_admin_rights(cid):
            member = await bot.get_chat_member(cid, call.from_user.id)
            if member.status not in ("administrator", "creator"):
                await bot.answer_callback_query(call.id, "⛔ Only admins can delete templates", show_alert=True)
                return

        if data.startswith("tmpldel_ask_"):
            name = _template_from_token(cid, data[len("tmpldel_ask_"):])
            if name is None:
                await bot.answer_callback_query(call.id, "That template no longer exists.", show_alert=True)
                return
            confirm_markup = InlineKeyboardMarkup(row_width=2)
            confirm_markup.add(
                InlineKeyboardButton("✅ Yes, delete", callback_data=f"tmpldel_yes_{callback_key(name)}"),
                InlineKeyboardButton("❌ Cancel", callback_data=f"tmpldel_no_{callback_key(name)}"),
            )
            await bot.answer_callback_query(call.id)
            await bot.send_message(
                cid,
                f"Delete template '{name}'? This cannot be undone — any recurring schedule on it will stop too.",
                reply_markup=confirm_markup,
            )
            return

        if data.startswith("tmpldel_no_"):
            await bot.answer_callback_query(call.id, "❌ Cancelled")
            await safe_edit_text(cid, call.message.message_id, "❌ Delete cancelled.")
            return

        if data.startswith("tmpldel_yes_"):
            name = _template_from_token(cid, data[len("tmpldel_yes_"):])
            if name is None:
                await bot.answer_callback_query(call.id, "That template no longer exists.", show_alert=True)
                return
            try:
                templates_svc.delete_one_template(cid, name, call.from_user.id, call.from_user.first_name)
                await bot.answer_callback_query(call.id, f"🗑 Deleted {name}")
                await safe_edit_text(cid, call.message.message_id, f"🗑 Template '{name}' deleted.")
            except incorrectParameter as e:
                await bot.answer_callback_query(call.id, str(e), show_alert=True)
            return

    except Exception as e:
        err_str = str(e)
        if "query is too old" in err_str or "query ID is invalid" in err_str:
            logging.warning(f"[{_ts()}] Stale template-delete callback ignored")
            return
        logging.exception("Error in template_delete_callback")
        try:
            await bot.answer_callback_query(call.id, "Error deleting template")
        except Exception:
            pass


# ── Idle re-engagement callback ───────────────────────────────────────────────

@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("idle_start_"))
async def idle_start_callback(call):
    """One-tap start-from-template from the idle-group re-engagement DM.

    Callback data: idle_start_<chat_id>_<admin_uid>. The DM was sent privately
    to that admin, and we additionally require the presser to BE that admin so
    a forwarded message can't let someone else start rollcalls in the group.
    """
    try:
        parts = call.data.split("_")  # ["idle", "start", "<chat_id>", "<uid>"]
        chat_id = int(parts[2])
        allowed_uid = int(parts[3])
        if call.from_user.id != allowed_uid:
            await bot.answer_callback_query(call.id, "This button isn't for you.", show_alert=True)
            return
        # Both ids above come from the button, and Telegram does not check
        # callback data against the buttons that were posted — a modified
        # client can pair its own user id with ANY group's chat id. So the
        # match proves nothing by itself: the presser must really be allowed
        # to start a rollcall in that group, right now.
        if not await can_administer_chat(chat_id, allowed_uid):
            await bot.answer_callback_query(
                call.id, "You're not an admin of that group any more.", show_alert=True)
            return

        import db as _db
        # Same filter as the idle nudge that sent this button.
        templates = [t for t in _db.get_templates(chat_id)
                     if not templates_svc.is_reserved_once_template_name(t.get("name"))]
        if not templates:
            await bot.answer_callback_query(call.id, "No templates found for that group.", show_alert=True)
            return

        from rollcall_manager import manager as _mgr
        if _mgr.get_rollcalls(chat_id):
            await bot.answer_callback_query(call.id, "A rollcall is already running there!", show_alert=True)
            return

        from check_reminders import _auto_start_from_template
        tmpl = templates[0]
        await _auto_start_from_template(chat_id, tmpl)

        await bot.answer_callback_query(call.id, "✅ Rollcall started!")
        try:
            await bot.edit_message_text(
                f"✅ Started a rollcall from '{tmpl.get('name')}' — check the group!",
                call.message.chat.id, call.message.message_id,
            )
        except Exception:
            pass  # cosmetic DM edit; success was already confirmed via answer_callback_query above
        logging.info(f"[idle-start] admin {allowed_uid} started template rollcall in chat {chat_id}")
    except Exception:
        logging.exception("idle_start_callback failed")
        try:
            await bot.answer_callback_query(call.id, "Could not start — try /start_template in the group.", show_alert=True)
        except Exception:
            pass  # already logged above; nothing more useful to do if even the alert fails
