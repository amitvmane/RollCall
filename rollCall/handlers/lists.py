"""
List handlers: /whos_in, /whos_out, /whos_maybe, /whos_waiting, /history, /buzz
"""
import asyncio
import logging

from bot_state import (
    bot, _is_buzz_rate_limited, _buzz_cooldowns, _BUZZ_COOLDOWN_SECONDS, _fmt_ended_at, _esc_md,
    reply_error,
)
from exceptions import (
    rollCallNotStarted, incorrectParameter, insufficientPermissions, parameterMissing,
)
from functions import admin_rights, roll_call_not_started
from rollcall_manager import manager
from services.common import ensure_rc_number
from db import (
    get_rollcall_history, mark_member_inactive, log_admin_action,
    upsert_chat_member,
)
from services import lists as lists_svc
from services.stats import session_display_date
from utils.text import parse_rc_suffix
from datetime import datetime


def _list_reply(rc, rc_number: int, rollcalls, text: str) -> str:
    """One list of one rollcall. With several open, a heading line names
    which one (it used to run into the list: "Friday Futsal In:"); with
    one, no stray leading space or trailing blank lines."""
    body = text.strip()
    if len(rollcalls) > 1:
        return f"{rc.title} (ID: {rc_number + 1})\n{body}"
    return body


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/whos_in")
@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/wi")
async def whos_in(message):
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")

        cid = message.chat.id
        pmts = message.text.split(" ")[1:]
        had_suffix = bool(pmts) and "::" in pmts[-1]
        rc_number, pmts = parse_rc_suffix(pmts)
        if had_suffix:
            ensure_rc_number(cid, rc_number, manager)

        rc = manager.get_rollcall(cid, rc_number)
        rollcalls = manager.get_rollcalls(cid)
        await bot.send_message(cid, _list_reply(rc, rc_number, rollcalls, rc.inListText()))

    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/whos_out")
@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/wo")
async def whos_out(message):
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")

        cid = message.chat.id
        pmts = message.text.split(" ")[1:]
        had_suffix = bool(pmts) and "::" in pmts[-1]
        rc_number, pmts = parse_rc_suffix(pmts)
        if had_suffix:
            ensure_rc_number(cid, rc_number, manager)

        rc = manager.get_rollcall(cid, rc_number)
        rollcalls = manager.get_rollcalls(cid)
        await bot.send_message(cid, _list_reply(rc, rc_number, rollcalls, rc.outListText()))

    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/whos_maybe")
@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/wm")
async def whos_maybe(message):
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")

        cid = message.chat.id
        pmts = message.text.split(" ")[1:]
        had_suffix = bool(pmts) and "::" in pmts[-1]
        rc_number, pmts = parse_rc_suffix(pmts)
        if had_suffix:
            ensure_rc_number(cid, rc_number, manager)

        rc = manager.get_rollcall(cid, rc_number)
        rollcalls = manager.get_rollcalls(cid)
        await bot.send_message(cid, _list_reply(rc, rc_number, rollcalls, rc.maybeListText()))

    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/whos_waiting")
@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/ww")
async def whos_waiting(message):
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")

        cid = message.chat.id
        pmts = message.text.split(" ")[1:]
        had_suffix = bool(pmts) and "::" in pmts[-1]
        rc_number, pmts = parse_rc_suffix(pmts)
        if had_suffix:
            ensure_rc_number(cid, rc_number, manager)

        rc = manager.get_rollcall(cid, rc_number)
        rollcalls = manager.get_rollcalls(cid)
        await bot.send_message(cid, _list_reply(rc, rc_number, rollcalls, rc.waitListText()))

    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/history")
async def history_command(message):
    cid = message.chat.id
    try:
        parts = message.text.strip().split()
        limit = 10
        page = 1
        if len(parts) > 1:
            try:
                limit = max(1, min(20, int(parts[1])))
            except ValueError:
                pass
        if len(parts) > 2:
            try:
                page = max(1, int(parts[2]))
            except ValueError:
                pass

        offset = (page - 1) * limit
        records = get_rollcall_history(cid, limit, offset)
        if not records:
            msg = "No ended rollcalls found for this chat yet." if page == 1 else f"No rollcalls found on page {page}."
            await bot.send_message(cid, msg)
            return

        start_num = offset + 1
        header = f"*📋 Rollcalls {start_num}–{start_num + len(records) - 1}*" + (f" (page {page})" if page > 1 else "") + ":"
        lines = [header, ""]
        for i, r in enumerate(records, start_num):
            ended = _fmt_ended_at(session_display_date(r))
            title = r.get("title") or "Untitled"
            in_count = r.get("in_count", 0)
            ghost_count = r.get("ghost_count", 0)
            if r.get("is_cancelled"):
                # Votes on a cancelled game aren't turnout — nobody played.
                lines.append(f"{i}. _{_esc_md(title)}_ — {ended}  🚫 cancelled")
                continue
            ghost_str = f"  👻 {ghost_count}" if ghost_count else ""
            lines.append(f"{i}. *{_esc_md(title)}* — {ended}  ✅ {in_count}{ghost_str}")

        if len(records) == limit:
            lines.append(f"\n_Use /history {limit} {page + 1} to see more_")

        await bot.send_message(cid, "\n".join(lines), parse_mode="Markdown")
    except Exception:
        logging.exception("Error in /history")
        await bot.send_message(cid, "Error fetching history, please try again later.")


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/buzz")
async def buzz_command(message):
    cid = message.chat.id
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")

        if _is_buzz_rate_limited(cid):
            remaining = int(_BUZZ_COOLDOWN_SECONDS - (datetime.now().timestamp() - _buzz_cooldowns.get(cid, 0))) + 1
            await bot.send_message(cid, f"⏳ /buzz was used recently. Please wait {remaining}s before buzzing again.")
            return

        msg = message.text.strip()
        parts = msg.split()
        # /buzz all — every member, rollcall or not, voted or not, muted too.
        # /buzz pending — everyone who hasn't voted, muted members included.
        # Plain /buzz — who hasn't voted, minus members who stopped answering.
        mode = parts[1].lower() if len(parts) > 1 and parts[1].lower() in ("all", "pending") else None
        if mode:
            parts = parts[:1] + parts[2:]

        # rc_number is None when ::N is NOT given (default = union across all
        # active rollcalls), or 0-based index when admin explicitly targets one.
        rc_number = None
        custom_msg = None
        filtered = []
        for part in parts[1:]:
            if part.startswith("::"):
                try:
                    rc_number = int(part.replace("::", "")) - 1
                except ValueError:
                    pass
            else:
                filtered.append(part)
        if filtered:
            # Sent as Markdown ("own_bat" must not break it); capped so the
            # note plus a chunk of mentions stays under Telegram's 4096.
            custom_msg = _esc_md(" ".join(filtered)[:900])

        no_rollcall = roll_call_not_started(message, manager) is False

        svc = lists_svc.get_non_responders(cid, rc_number, include_muted=mode is not None)
        if mode == "all":
            # Everyone the bot knows in this group — a heads-up, not a "have
            # you voted?" nudge, so it is not logged as an unanswered buzz.
            from db import get_active_members
            svc = dict(svc, candidates=get_active_members(cid) or [], muted=[])
            no_rollcall = True
        candidates = svc["candidates"]
        rollcall_titles = svc["rollcall_titles"]
        # Skipped for ignoring buzzes (services/buzz_mute) — said, not hidden.
        muted = svc.get("muted") or []
        muted_note = (f"\n\n🔕 Not pinged: {len(muted)} member(s) who didn't answer the last few buzzes "
                      f"(/buzz\\_mute)." if muted else "")

        if not no_rollcall and not svc["has_active_rollcall"]:
            no_rollcall = True  # treat as no-rollcall buzz

        # "No members known" only when the bot truly knows nobody. It used to
        # fire whenever nobody was LEFT to ping, so "everyone has voted" below
        # could never be reached.
        if not svc.get("members_known", bool(candidates)):
            await bot.send_message(
                cid,
                "No known group members yet. Members are recorded the first time they vote in any rollcall."
            )
            return

        if not candidates and no_rollcall:
            await bot.send_message(cid, "Nobody left to ping." + muted_note)
            return

        if not no_rollcall and not candidates:
            if muted:
                msg_text = "Nobody left to ping." + muted_note
            elif rc_number is not None or len(rollcall_titles) == 1:
                title = rollcall_titles[0] if rollcall_titles else "this rollcall"
                msg_text = f"✅ Everyone the bot knows has already voted on *{_esc_md(title)}*!"
            else:
                msg_text = "✅ Everyone the bot knows has already voted on at least one active rollcall!"
            await bot.send_message(cid, msg_text, parse_mode="Markdown")
            return

        # A few at a time: /buzz all can be a hundred members, and a hundred
        # getChatMember calls at once trips Telegram's flood limit.
        gate = asyncio.Semaphore(8)

        async def _check_member(u):
            async with gate:
                return await _check_member_now(u)

        async def _check_member_now(u):
            uid = u['user_id']
            try:
                member = await asyncio.wait_for(bot.get_chat_member(cid, uid), timeout=5.0)
                if member.status in ("left", "kicked"):
                    mark_member_inactive(cid, uid)
                    return None
                return u
            except asyncio.TimeoutError:
                logging.warning(f"[/buzz] Timeout checking member {uid} — keeping in ping list")
                return u
            except Exception:
                return None

        results = await asyncio.gather(*[_check_member(u) for u in candidates])
        # chat_members PK already guarantees one row per (chat_id, user_id),
        # but dedupe defensively here so a corrupted or backfilled DB can't
        # produce duplicate @mentions in a single buzz.
        to_ping = []
        seen_uids = set()
        for u in results:
            if u is None:
                continue
            uid = u.get('user_id')
            if uid in seen_uids:
                continue
            seen_uids.add(uid)
            to_ping.append(u)

        if not to_ping:
            if no_rollcall:
                await bot.send_message(cid, "All known members appear to have left the group.")
            else:
                if rc_number is not None or len(rollcall_titles) == 1:
                    title = rollcall_titles[0] if rollcall_titles else "this rollcall"
                    msg_text = f"✅ Everyone the bot knows has already voted on *{_esc_md(title)}*!"
                else:
                    msg_text = "✅ Everyone the bot knows has already voted on at least one active rollcall!"
                await bot.send_message(cid, msg_text, parse_mode="Markdown")
            return

        # Telegram refuses a message over 4096 characters — the whole buzz
        # would be lost. Mentions go in chunks; the first carries the note.
        chunks = _mention_chunks(to_ping)
        mentions = chunks[0]

        async def _rest():
            for more in chunks[1:]:
                await bot.send_message(cid, more, parse_mode="Markdown")

        if no_rollcall:
            note = custom_msg or "Just a heads-up from the group! 👋"
            await bot.send_message(cid, f"📣 {note}\n\n{mentions}", parse_mode="Markdown")
            await _rest()
        else:
            if custom_msg:
                note = custom_msg
            elif rc_number is not None or len(rollcall_titles) == 1:
                title = rollcall_titles[0] if rollcall_titles else "this rollcall"
                note = f"rollcall *{_esc_md(title)}* is open — have you voted?"
            else:
                titles = ", ".join(f"*{_esc_md(t)}*" for t in rollcall_titles)
                note = f"active rollcalls ({titles}) are open — have you voted?"
            await bot.send_message(cid, f"👋 Hey {mentions}\n\n{note}{muted_note}", parse_mode="Markdown")
            await _rest()
            from services import buzz_mute
            buzz_mute.record(cid, svc.get("rollcall_ids") or [], [u["user_id"] for u in to_ping])
        log_admin_action(cid, message.from_user.id, message.from_user.first_name, "buzz",
                         details=f"pinged {len(to_ping)} member(s)" + (f" ({mode})" if mode else ""))

    except Exception as e:
        await reply_error(cid, e)


_MENTION_CHUNK = 3000   # leaves room for the note (custom messages are capped)


def _mention_chunks(users: list) -> list:
    """The mentions of _build_mention_list, split so no message passes
    Telegram's 4096-character limit (never mid-mention)."""
    chunks, cur = [], ""
    for u in users:
        one = _build_mention_list([u])
        if not one:
            continue
        if cur and len(cur) + 1 + len(one) > _MENTION_CHUNK:
            chunks.append(cur)
            cur = one
        else:
            cur = f"{cur} {one}" if cur else one
    chunks.append(cur)
    return chunks


def _build_mention_list(users: list) -> str:
    parts = []
    for u in users:
        uid = u.get('user_id')
        username = u.get('username')
        name = (u.get('first_name') or username or str(uid)).strip()
        safe_name = name.replace("[", "\\[").replace("]", "\\]").replace("_", "\\_").replace("*", "\\*")
        from identity_space import is_local_user
        if username:
            parts.append(f"@{_esc_md(username)}")
        elif uid and is_local_user(uid):
            parts.append(safe_name)   # no Telegram account to link to
        elif uid:
            parts.append(f"[{safe_name}](tg://user?id={uid})")
    return " ".join(parts)


# ── /buzz_mute, /buzz_unmute — stop pinging people who never answer ──────────

def _buzz_mute_status(cid: int) -> str:
    from services import buzz_mute
    after = buzz_mute.threshold(cid)
    if after <= 0:
        return ("🔔 Everyone is pinged by /buzz, auto-buzz and reminders, however often they ignore it.\n"
                "/buzz_mute 3 — skip people after 3 unanswered buzzes in a row.")
    muted = buzz_mute.muted_members(cid)
    lines = [f"🔕 Members who don't answer {after} buzzes in a row (on finished games) are skipped "
             "by /buzz, auto-buzz and reminders. Any vote of theirs brings them back."]
    lines.append("Skipped now: " + (", ".join(f"{m['name']} ({m['unanswered']})" for m in muted)
                                   if muted else "nobody"))
    lines.append("/buzz_mute <N> · /buzz_mute off · /buzz_unmute <name>")
    return "\n".join(lines)


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/buzz_mute")
async def buzz_mute_command(message):
    """Show or set how many unanswered buzzes in a row before someone is skipped."""
    cid = message.chat.id
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /buzz_mute")
        from services import buzz_mute
        args = message.text.split()[1:]
        if args:
            arg = args[0].lower()
            after = 0 if arg in ("off", "0", "disable") else None
            if after is None:
                try:
                    after = int(arg)
                except ValueError:
                    raise incorrectParameter("Use a number 1-20, or off. Example: /buzz_mute 3")
                if after < 1:
                    raise incorrectParameter("Use a number 1-20, or off.")
            buzz_mute.set_threshold(cid, after, message.from_user.id, message.from_user.first_name or "admin")
        await bot.send_message(cid, _buzz_mute_status(cid))
    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/buzz_unmute")
async def buzz_unmute_command(message):
    """Ping a skipped member again (clears their unanswered buzzes)."""
    cid = message.chat.id
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /buzz_unmute")
        from services import buzz_mute
        query = " ".join(message.text.split()[1:]).strip()
        if not query:
            raise parameterMissing("Who? /buzz_unmute <name or @username> — /buzz_mute lists who is skipped.")
        uid = buzz_mute.find_member(cid, query)
        if uid is None:
            raise incorrectParameter(f"'{query}' isn't being skipped. /buzz_mute lists who is.")
        buzz_mute.unmute(cid, uid, message.from_user.id, message.from_user.first_name or "admin")
        await bot.send_message(cid, f"🔔 {query.lstrip('@')} will be pinged again.")
    except Exception as e:
        await reply_error(message, e)


# ── /auto_buzz — smart escalation config ─────────────────────────────────────

@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/auto_buzz")
async def auto_buzz_command(message):
    """Configure automatic non-voter pings N hours before a rollcall's close time."""
    cid = message.chat.id
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /auto_buzz")

        from db import update_chat_settings, get_or_create_chat
        args = message.text.split()[1:]

        if not args:
            current = int(get_or_create_chat(cid).get("auto_buzz_hours") or 0)
            status = f"ON — non-voters pinged {current}h before close" if current else "OFF"
            await bot.send_message(
                cid,
                f"🔔 Auto-buzz is {status}.\n"
                "Usage: /auto_buzz <hours 1-48> to enable · /auto_buzz off to disable.\n"
                "Only fires for rollcalls with a close time (/srt), once per rollcall, "
                "and skips groups whose IN list is already full."
            )
            return

        arg = args[0].lower()
        if arg in ("off", "0", "disable"):
            update_chat_settings(cid, auto_buzz_hours=0)
            await bot.send_message(cid, "🔕 Auto-buzz disabled.")
            return

        try:
            hours = int(arg)
        except ValueError:
            raise incorrectParameter("Hours must be a number 1-48, or 'off'. Example: /auto_buzz 3")
        if not 1 <= hours <= 48:
            raise incorrectParameter("Hours must be between 1 and 48.")

        update_chat_settings(cid, auto_buzz_hours=hours)
        log_admin_action(cid, message.from_user.id, message.from_user.first_name,
                         "auto_buzz", details=f"set to {hours}h")
        await bot.send_message(
            cid,
            f"🔔 Auto-buzz enabled — members who haven't voted will be pinged "
            f"*{hours}h before* each rollcall's close time (once per rollcall, "
            f"skipped if the IN list is full).",
            parse_mode="Markdown",
        )
    except Exception as e:
        await reply_error(cid, e)


# ── /remind_before_close, /remind_after_open — private DM reminders ──────────
# Siblings of /auto_buzz above: same window/one-shot shape, but DM each
# non-voter individually instead of @-mentioning them in the group. A chat
# can run auto-buzz, either of these, both, or neither independently.

async def _reminder_hours_command(message, field: str, label: str, usage_example: str):
    cid = message.chat.id
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions(f"Admin only: {usage_example.split()[0]}")

        from db import update_chat_settings, get_or_create_chat
        args = message.text.split()[1:]

        if not args:
            current = int(get_or_create_chat(cid).get(field) or 0)
            status = f"ON — {label} {current}h" if current else "OFF"
            await bot.send_message(
                cid,
                f"⏰ Reminder DMs ({label}) are {status}.\n"
                f"Usage: {usage_example} <hours 1-168> to enable · {usage_example} off to disable.\n"
                "Non-voters are DM'd individually (not mentioned in the group), once per rollcall."
            )
            return

        arg = args[0].lower()
        if arg in ("off", "0", "disable"):
            update_chat_settings(cid, **{field: 0})
            await bot.send_message(cid, "🔕 Reminder DMs disabled.")
            return

        try:
            hours = int(arg)
        except ValueError:
            raise incorrectParameter(f"Hours must be a number 1-168, or 'off'. Example: {usage_example} 3")
        if not 1 <= hours <= 168:
            raise incorrectParameter("Hours must be between 1 and 168 (1 week).")

        update_chat_settings(cid, **{field: hours})
        log_admin_action(cid, message.from_user.id, message.from_user.first_name,
                         field, details=f"set to {hours}h")
        # Rollcalls already open with no close time have no loop running;
        # /remind_after_open must still reach them.
        from check_reminders import ensure_reminder_loop
        ensure_reminder_loop(cid)
        await bot.send_message(
            cid,
            f"⏰ Reminder DMs enabled — members who haven't voted will be DM'd "
            f"*{label} {hours}h* (once per rollcall).",
            parse_mode="Markdown",
        )
    except Exception as e:
        await reply_error(cid, e)


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/remind_before_close")
@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/rbc")
async def remind_before_close_command(message):
    """Configure private DM reminders to non-voters N hours before a rollcall's close time."""
    await _reminder_hours_command(message, "reminder_before_close_hours", "before close", "/remind_before_close")


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/remind_after_open")
@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/rao")
async def remind_after_open_command(message):
    """Configure private DM reminders to non-voters N hours after a rollcall opens."""
    await _reminder_hours_command(message, "reminder_after_open_hours", "after open", "/remind_after_open")
