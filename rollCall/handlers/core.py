"""
Core handlers: /start, /help, /rollcalls, /version, /set_admins, /unset_admins, /timezone, /broadcast
"""
import logging
import os

from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

from bot_state import bot, guarded, reply_error, send_long
from config import ADMINS
from exceptions import insufficientPermissions, parameterMissing
from functions import admin_rights, auto_complete_timezone
from rollcall_manager import manager
from db import get_all_chat_ids
from services import settings as settings_svc
from services.web import get_group_web_token
from commands_registry import (
    COMMANDS, lookup_command, all_names_and_aliases,
    USER_CATEGORY_ORDER, ADMIN_CATEGORY_ORDER, CATEGORY_EMOJI,
)

try:
    # Already pinned in requirements.lock — used here for "did you mean…?"
    from Levenshtein import distance as _lev_distance  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - extremely defensive
    def _lev_distance(a, b):
        return abs(len(a) - len(b)) + sum(1 for x, y in zip(a, b) if x != y)


def _esc_md(text):
    """Escape Markdown v1 special characters in a value we're about to render."""
    if not text:
        return text or ""
    for c in ('_', '*', '`', '['):
        text = text.replace(c, f'\\{c}')
    return text


def _format_cmd_line(cmd):
    """One-line summary entry: `/name (also /alias)  args  — summary`."""
    aliases = cmd.get("aliases") or []
    alias_part = f" (also /{', /'.join(aliases)})" if aliases else ""
    args = cmd.get("args") or ""
    args_part = f" {_esc_md(args)}" if args else ""
    return f"/{_esc_md(cmd['name'])}{_esc_md(alias_part)}{args_part} — {_esc_md(cmd['summary'])}"


def _render_command_list(scope_set, category_order, header):
    """Render the user or admin /help view from the COMMANDS registry."""
    by_cat = {}
    for c in COMMANDS:
        if c["scope"] not in scope_set:
            continue
        by_cat.setdefault(c["category"], []).append(c)

    ordered_cats = [c for c in category_order if c in by_cat]
    # Any category that wasn't in the order list goes to the end, alphabetised.
    for cat in sorted(by_cat):
        if cat not in ordered_cats:
            ordered_cats.append(cat)

    parts = [header, ""]
    for cat in ordered_cats:
        emoji = CATEGORY_EMOJI.get(cat)
        prefix = f"{emoji} " if emoji else ""
        parts.append(f"{prefix}*{_esc_md(cat)}*")
        for c in by_cat[cat]:
            parts.append(_format_cmd_line(c))
        parts.append("")

    parts.append("💡 `/help <command>` shows details — e.g. `/help start_roll_call`")
    parts.append("💡 Add `::2` or `::3` to target a specific rollcall when multiple are active")
    web_url = _help_web_url()
    if web_url:
        parts.append(f"🌐 Full searchable reference: {web_url}")
    parts.append("🔌 Connect another app or platform: `/help api`")
    return "\n".join(parts)


_API_HELP_WORDS = ("api", "integration", "integrations", "webhook", "webhooks", "partner")


def _render_api_help() -> str:
    """/help api — how another app or platform plugs into RollCall."""
    web_url = _help_web_url()
    guide = (f"{web_url}/api (interactive reference: {web_url}/api/reference)" if web_url
             else "docs/API.md in the RollCall repo")
    return "\n".join([
        "🔌 *Connect another app or platform*",
        "",
        "Other apps can read a group's rollcalls, take votes, and get told the moment "
        "something changes (webhooks).",
        "",
        "1. A group admin opens the group's web page (/weblink) → *Admin → Integrations*.",
        "2. *Make key* for the app — read, vote, or admin (admin keys: owners only).",
        "3. Optionally *Add webhook* — the app's https address, and which events to send.",
        "4. Send the developer the guide: " + guide,
        "",
        "Keys belong to one group, expire, and can be revoked on the same screen.",
    ])


def _render_command_detail(cmd):
    """Detail card for /help <name>."""
    aliases = cmd.get("aliases") or []
    alias_line = ", ".join(f"/{a}" for a in aliases) if aliases else "—"
    args = cmd.get("args") or "—"
    sample = cmd.get("sample") or "—"
    details = cmd.get("details") or cmd.get("summary") or ""

    lines = [
        f"*/{_esc_md(cmd['name'])}*",
        f"_{_esc_md(cmd['scope'].replace('_', ' ').title())} command — {_esc_md(cmd['category'])}_",
        "",
        _esc_md(cmd["summary"]),
        "",
        f"*Aliases:* {_esc_md(alias_line)}",
        f"*Arguments:* {_esc_md(args)}",
        f"*Example:* `{sample}`",  # leave sample raw inside code-span for readability
        "",
        _esc_md(details),
    ]
    return "\n".join(lines)


def _help_web_url() -> str:
    """Public URL of the searchable web command reference, or "" if
    WEB_BASE_URL isn't configured (self-hosted bots without a public web
    deployment) -- same env var + empty-if-unset pattern as
    handlers/lifecycle._group_web_url, just without a per-chat token
    since /help/ isn't group-scoped."""
    base = os.environ.get("WEB_BASE_URL", "").rstrip("/")
    return f"{base}/help" if base else ""


_QUICK_START_NAMES = ["start_roll_call", "in", "whos_in", "stats"]


def _render_quick_start():
    """A handful of the most common commands with real examples, shown
    before the full category dump -- 92 commands across 12 categories is a
    lot to scan for a first-time user's first /help."""
    lines = ["💡 *Quick start*"]
    for name in _QUICK_START_NAMES:
        cmd = lookup_command(name)
        if cmd is None:
            continue
        lines.append(f"`{cmd['sample']}` — {_esc_md(cmd['summary'])}")
    lines.append("`/help admin` — see admin-only commands")
    lines.append("")
    return "\n".join(lines)


def _search_by_category(query):
    """Commands whose category matches `query` (case-insensitive
    substring, e.g. 'dues' -> 'Dues & Fund'). Returns [] if nothing
    matches -- callers fall through to keyword search."""
    q = query.strip().lower()
    if not q:
        return []
    matched_cats = {c["category"] for c in COMMANDS if q in c["category"].lower()}
    if not matched_cats:
        return []
    return [c for c in COMMANDS if c["category"] in matched_cats]


def _search_by_keyword(query, limit=10):
    """Commands whose summary or details mention `query` (case-insensitive
    substring). Capped so a very generic word doesn't dump half the
    registry."""
    q = query.strip().lower()
    if not q:
        return []
    out = []
    for c in COMMANDS:
        haystack = f"{c['summary']} {c.get('details', '')}".lower()
        if q in haystack:
            out.append(c)
            if len(out) >= limit:
                break
    return out


def _render_search_results(cmds, header):
    """Mini command list for a category/keyword search hit -- same
    per-line format as the full /help list, just not grouped by category
    (the results are usually already one category, or a scattered handful
    across a few)."""
    parts = [header, ""]
    for c in cmds:
        parts.append(_format_cmd_line(c))
    parts.append("")
    parts.append("💡 `/help <command>` shows full details and an example")
    return "\n".join(parts)


def _suggest_command(query):
    """Return the closest command name/alias by Levenshtein distance, or None
    if nothing's within 2 edits. Defends against typos in /help <cmd>."""
    if not query:
        return None
    q = query.strip().lstrip('/').lower()
    if not q:
        return None
    best, best_d = None, 999
    for candidate in all_names_and_aliases():
        d = _lev_distance(q, candidate)
        if d < best_d:
            best, best_d = candidate, d
    if best_d <= 2:
        return best
    return None


@bot.message_handler(func=lambda m: (
    m.chat.type == "private"
    and m.text.split()[0].split("@")[0].lower() == "/start"
    and len(m.text.split()) > 1
    and m.text.split()[1].startswith("v_")
))
@guarded
async def handle_tg_verify(message):
    """Telegram deep-link identity verification: /start v_{code}

    Opening the link only ASKS. Codes are minted by an unauthenticated
    endpoint, so whoever minted one can send the deep link to someone else;
    if tapping it verified straight away, the minter's status poll would
    receive the tapper's identity. The explicit Confirm tap (below) is what
    marks the code, after a warning that names exactly that trick.
    """
    import db as _db
    code = message.text.split()[1][2:]  # strip "v_" prefix
    row = _db.get_web_verify_token(code)
    if row is None or row.get("tg_user_id") or row.get("used_at"):
        await bot.send_message(
            message.chat.id,
            "⚠️ This verification link has expired or already been used. Go back to the web page and try again.",
        )
        return
    if row.get("merge_from_uid"):
        # An email account asking to be joined to this Telegram one. Says so,
        # and which — "sign me in?" would hide what is being agreed to.
        from services.account_merge import impact
        from services.email_auth import connect_label
        local = int(row["merge_from_uid"])
        label = connect_label(local)
        kb = InlineKeyboardMarkup()
        kb.add(InlineKeyboardButton("✅ Yes, connect", callback_data=f"tgv_ok:{code}"))
        kb.add(InlineKeyboardButton("✖️ No, cancel", callback_data=f"tgv_no:{code}"))
        await bot.send_message(
            message.chat.id,
            f"🔗 Approve joining two accounts?\n\nThe RollCall email account {label} asks to become "
            f"one with this Telegram account.\n\n{impact(local, label)}\n\n"
            "Only tap Yes if you started this on the RollCall page just now and that email is yours. "
            "You'll see both accounts there and confirm before anything changes.",
            reply_markup=kb,
        )
        return
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("✅ Yes, sign me in", callback_data=f"tgv_ok:{code}"))
    kb.add(InlineKeyboardButton("✖️ No, cancel", callback_data="tgv_no"))
    await bot.send_message(
        message.chat.id,
        "🔐 A browser is asking to sign in to RollCall as you.\n\n"
        "Only continue if you started this yourself on the RollCall web page "
        "just now. If someone sent you this link, tap No — confirming would "
        "sign THEM in as you.",
        reply_markup=kb,
    )


@bot.callback_query_handler(func=lambda call: call.data and (
    call.data.startswith(("tgv_ok:", "tgv_no:")) or call.data == "tgv_no"
))
async def handle_tg_verify_confirm(call):
    """The Confirm/Cancel tap on the /start v_{code} prompt."""
    import db as _db
    chat = call.message.chat if call.message else None
    try:
        await bot.answer_callback_query(call.id)
    except Exception:
        logging.debug("tg verify: answer_callback_query failed", exc_info=True)
    # Private chat only: in a DM the only person who can tap is its owner.
    if chat is None or chat.type != "private":
        return
    if call.data.startswith("tgv_no:"):
        _db.refuse_web_verify_token(call.data.split(":", 1)[1])
        await bot.edit_message_text("✖️ Cancelled. Your accounts stay separate and nothing was changed.",
                                    chat.id, call.message.message_id)
        return
    if call.data == "tgv_no":
        await bot.edit_message_text(
            "✖️ Sign-in cancelled. Nothing was shared with the browser.",
            chat.id, call.message.message_id,
        )
        return
    code = call.data.split(":", 1)[1]
    user = call.from_user
    tg_name = user.first_name or (f"@{user.username}" if user.username else str(user.id))
    merging = (_db.get_web_verify_token(code) or {}).get("merge_from_uid")
    success = _db.mark_web_verify_token(code, user.id, tg_name, tg_username=user.username or None)
    if success and merging:
        await bot.edit_message_text(
            "✅ Approved. Go back to the RollCall page: it shows both accounts, and nothing "
            "changes until you tap Merge accounts there.",
            chat.id, call.message.message_id,
        )
    elif success:
        await bot.edit_message_text(
            f"✅ *{_esc_md(tg_name)}*, your browser has been verified.\n\nReturn to the web page — it will update automatically.",
            chat.id, call.message.message_id,
            parse_mode="Markdown",
        )
    else:
        await bot.edit_message_text(
            "⚠️ This verification link has expired or already been used. Go back to the web page and try again.",
            chat.id, call.message.message_id,
        )


def _onboarding_keyboard(cid):
    """Inline buttons for the bot-join welcome. Web buttons appear only when
    WEB_BASE_URL is configured; the intro/web-panel links can't be typed as
    commands, so surfacing them as buttons is the only place they add value.
    Returns None when web voting isn't configured (plain-text welcome)."""
    import os
    from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

    base = os.environ.get("WEB_BASE_URL", "").rstrip("/")
    if not base:
        return None
    try:
        from services.web import get_group_web_token
        token = get_group_web_token(cid)
    except Exception:
        logging.exception("onboarding keyboard: get_group_web_token failed")
        return None

    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("🌐 What is RollCall?", url=base + "/"))
    kb.add(InlineKeyboardButton("🔗 Open group web panel", url=f"{base}/web/group/{token}"))
    return kb


@bot.message_handler(content_types=["new_chat_members"])
async def on_new_chat_members(message):
    """Send onboarding when the bot itself is added to a group."""
    try:
        me = await bot.get_me()
        if not any(m.id == me.id for m in (message.new_chat_members or [])):
            return
        cid = message.chat.id
        manager.get_chat(cid)
        # message.from_user is whoever added the bot — almost always a group
        # admin, so the setup checklist is addressed to them by name while
        # members get the one-liner they actually need.
        adder = getattr(message.from_user, "first_name", None) or "Admins"
        await bot.send_message(
            cid,
            "👋 Hi! I'm *RollCall* — attendance for your group, made simple.\n\n"
            "*Members* — voting is all you need:\n"
            "• /in /out /maybe, or just tap the buttons on a rollcall panel\n\n"
            f"*{_esc_md(adder)}, setting the group up?* In order:\n"
            "1. /src — start your first rollcall (end it with /erc)\n"
            "2. /set\\_template + /schedule\\_template — auto-start your weekly game\n"
            "3. /enable\\_dues — cost splitting & penalties (guided setup)\n"
            "4. /weblink — permanent web voting link for the group\n\n"
            "Run /help at any time, or /help admin for the full admin list.",
            parse_mode="Markdown",
            reply_markup=_onboarding_keyboard(cid),
        )
    except Exception:
        logging.exception("on_new_chat_members error")


def _welcome_text(private: bool) -> str:
    """What /start says: how to get going, in the order people need it."""
    base = os.environ.get("WEB_BASE_URL", "").rstrip("/")
    if private:
        return ("👋 Hi! I'm RollCall — I run sign-ups for groups' games and events.\n\n"
                "• Add me to your Telegram group, then an admin types /src Friday football\n"
                "• Everyone taps ✅ IN, ❌ OUT or ❓ MAYBE on the rollcall\n"
                + (f"• No Telegram in your group? Start on the web: {base}/web/?create=1\n" if base else "")
                + "\n/help lists every command.")
    return ("👋 Hi! I'm RollCall — I run sign-ups for this group's games and events.\n\n"
            "Get started:\n"
            "• /src Friday football — start a rollcall (admins)\n"
            "• Everyone taps ✅ IN, ❌ OUT or ❓ MAYBE on it\n"
            "• /weblink — the group's web page: vote, stats and dues, even without Telegram\n"
            "• /teams — split the IN list into teams\n\n"
            "/help lists every command · /help admin for admins")


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0] == "/start")
@guarded
async def welcome_and_explanation(message):
    cid = message.chat.id
    manager.get_chat(cid)
    if await admin_rights(message, manager) is False:
        await bot.send_message(cid, "Admin-only mode is on in this group, so you don't have permission "
                                    "to use commands here — vote with the buttons on a rollcall instead.")
        return
    await bot.send_message(cid, _welcome_text(private=cid > 0))


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/help")
@guarded
async def help_commands(message):
    """Five forms:
      /help              → quick-start + user-command list
      /help admin        → admin-command list (incl. super-admin docs)
      /help <command>    → detail card for one command (name OR any alias)
      /help <category>   → every command in that category, e.g. "/help dues"
      /help <keyword>    → every command whose summary/details mention it
    Unknown <command> falls back to a fuzzy "did you mean…?" hint.
    Everything renders from the COMMANDS registry in commands_registry.py."""
    parts = message.text.strip().split()
    if len(parts) <= 1:
        await send_long(
            message.chat.id,
            _render_quick_start() + "\n" + _render_command_list({"user"}, USER_CATEGORY_ORDER, "🎯 *RollCall — User Commands*"),
            parse_mode='Markdown',
        )
        return

    arg = parts[1].lower().lstrip('/')
    if arg == "admin":
        await send_long(
            message.chat.id,
            _render_command_list({"user", "admin", "super_admin"}, ADMIN_CATEGORY_ORDER, "⚙️ *RollCall — Admin Commands*"),
            parse_mode='Markdown',
        )
        return

    cmd = lookup_command(arg)
    if cmd is not None:
        await send_long(message.chat.id, _render_command_detail(cmd), parse_mode='Markdown')
        return

    # No exact command match — try category, then keyword, before giving up
    # on a fuzzy typo guess. "dues"/"ghost"/"template" etc. aren't command
    # names themselves but are exactly what a user unsure of the exact
    # command would type.
    if arg.lower() in _API_HELP_WORDS:
        await send_long(message.chat.id, _render_api_help(), parse_mode='Markdown')
        return

    by_category = _search_by_category(arg)
    if by_category:
        await send_long(
            message.chat.id,
            _render_search_results(by_category, f"🔎 *{_esc_md(arg.title())} commands*"),
            parse_mode='Markdown',
        )
        return

    by_keyword = _search_by_keyword(arg)
    if by_keyword:
        await send_long(
            message.chat.id,
            _render_search_results(by_keyword, f"🔎 *Commands matching \"{_esc_md(arg)}\"*"),
            parse_mode='Markdown',
        )
        return

    # Unknown command — offer a suggestion if one is close.
    suggestion = _suggest_command(arg)
    if suggestion:
        await send_long(
            message.chat.id,
            f"No command `/{_esc_md(arg)}` — did you mean `/{_esc_md(suggestion)}`? Try `/help {suggestion}`.",
            parse_mode='Markdown',
        )
    else:
        web_url = _help_web_url()
        web_hint = f" Or browse/search the full list: {web_url}" if web_url else ""
        await send_long(
            message.chat.id,
            f"No command `/{_esc_md(arg)}`. Use /help or /help admin to see the list.{web_hint}",
            parse_mode='Markdown',
        )


@bot.message_handler(func=lambda message: message.text.split(" ")[0].split("@")[0].lower() == "/set_admins")
async def set_admins(message):
    cid = message.chat.id
    try:
        member = await bot.get_chat_member(cid, message.from_user.id)
        if member.status not in ['administrator', 'creator']:
            await bot.send_message(cid, "You don't have permissions to use this command :(")
            return
        settings_svc.set_admin_rights(cid, True, message.from_user.id, message.from_user.first_name)
        await bot.send_message(cid, 'Admin permissions activated')
    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.split(" ")[0].split("@")[0].lower() == "/unset_admins")
async def unset_admins(message):
    cid = message.chat.id
    try:
        member = await bot.get_chat_member(cid, message.from_user.id)
        if member.status not in ['administrator', 'creator']:
            await bot.send_message(cid, "You don't have permissions to use this command :(")
            return
        settings_svc.set_admin_rights(cid, False, message.from_user.id, message.from_user.first_name)
        await bot.send_message(cid, 'Admin permissions disabled')
    except Exception as e:
        await reply_error(message, e)


def _uptime_lines() -> list:
    """Uptime, last outage, and trailing availability — for /health.

    Every other line in /health answers "is this alive right now". These
    answer "and how much of the time has it been", which is the one question
    the bot could never be asked before: an outage that also took the watchdog
    down used to leave no record anywhere.

    Best-effort by design — a health report must still render when the thing
    reporting on health is itself the broken part.
    """
    try:
        import uptime as _uptime

        out = [f"⏱ Uptime: {_uptime.format_duration(_uptime.uptime_seconds())}"]

        # What the bot is actually HEARING. Broken out per update type
        # because that is what names the fault: in Sept 2026 messages kept
        # arriving normally while button presses had stopped for three days,
        # and a single combined timestamp would have looked perfectly healthy
        # the entire time.
        from bot_state import update_ages
        ages = update_ages()
        if ages:
            from runner import UPDATE_STALE_SECONDS
            label = {"message": "commands", "callback_query": "button taps"}
            worst = max(ages.values())
            icon = "📨" if worst < UPDATE_STALE_SECONDS else "🔴"
            parts = [f"{label.get(k, k)} {_uptime.format_duration(v)} ago"
                     for k, v in ages.items()]
            out.append(f"{icon} Last received: " + " · ".join(parts))
        else:
            out.append("📭 Last received: nothing yet since restart")

        gap = _uptime.boot_gap()
        if gap:
            out.append(
                f"🔌 Last downtime: {_uptime.format_duration(gap['sec'])} "
                f"(before this restart)"
            )

        s = _uptime.summary()
        if s["availability"] is not None and s["window_sec"] > 3600:
            window = _uptime.format_duration(s["window_sec"])
            out.append(
                f"📈 {s['availability']:.2f}% up over the last {window} — "
                f"{s['outages']} outage(s), {_uptime.format_duration(s['downtime_sec'])} down"
            )
        return out
    except Exception:
        logging.exception("[health] uptime block failed")
        return ["⏱ Uptime: unavailable"]


def _audit_line(private: bool) -> str:
    """The nightly data audit, for /health. The problem lines name groups and
    members by id — shown only in a private chat with the owner, never in a
    group the owner happens to type /health in."""
    try:
        from backup_status import audit_status
        from bot_state import _esc_md
        a = audit_status()
        if a["status"] == "OK":
            return f"✅ Data audit: all numbers agree (last run {a['at'] or '?'})"
        if a["status"] == "NA":
            return "➖ Data audit: not run yet (runs after each nightly backup)"
        if a["status"] == "STALE":
            return f"🔴 *Data audit STALE* — last run {_esc_md(str(a['at']))}"
        head = (f"🔴 *Data audit: {a['problems']} problem(s)*" if a["status"] == "FAIL"
                else "🔴 *Data audit could not run*")
        if not private:
            return head + " — details in a DM, or `make data-audit` on the server"
        return "\n".join([head] + [f"   • {_esc_md(s)}" for s in a["sample"][:5]]
                         + ["   `make data-audit` on the server for the full list"])
    except Exception:
        logging.exception("/health audit line failed")
        return "❓ Data audit: unavailable"


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/health" and message.from_user.id in ADMINS)
async def health_command(message):
    """Bot/DB/backup status, from Telegram.

    The backup line is the point. A stopped backup sidecar produces no
    symptom until the day you need a snapshot — the sidecar was dead for
    three weeks in Aug 2026 and nothing said so. Making it answerable from
    the phone you already have removes the "remember to SSH in and check"
    step that no-one actually performs.
    """
    cid = message.chat.id
    try:
        import db as _db
        from backup_status import (backup_freshness, remote_sync_freshness,
                                   BACKUP_MAX_AGE_HOURS, BACKUP_SYNC_MAX_AGE_HOURS)

        db_ok = _db.db_ping()
        b = backup_freshness()

        icon = {"OK": "✅", "STALE": "🔴", "MISSING": "🔴", "NA": "➖"}.get(b["status"], "❓")
        if b["status"] == "OK":
            backup_line = f"{icon} Backup: {b['age_hours']}h old — `{b['newest']}`"
        elif b["status"] == "STALE":
            backup_line = (
                f"{icon} *Backup STALE* — newest is {b['age_hours']}h old "
                f"(limit {BACKUP_MAX_AGE_HOURS}h)\n"
                f"   The db-backup sidecar is probably not running."
            )
        elif b["status"] == "MISSING":
            backup_line = f"{icon} *No backups found* — the db-backup sidecar is not running."
        else:
            backup_line = f"{icon} Backup: not applicable ({b['label']})"

        # Off-site copy — the one that survives losing the machine. Reported
        # next to the local snapshot because "a backup exists" and "a backup
        # exists somewhere else" are different questions, and only the second
        # one helps the day the disk does not come back.
        r = remote_sync_freshness()
        if r["status"] == "OK":
            offsite_line = f"✅ Off-site: synced {r['age_hours']}h ago"
        elif r["status"] == "STALE":
            offsite_line = (
                f"🔴 *Off-site sync STALE* — last success {r['age_hours']}h ago "
                f"(limit {BACKUP_SYNC_MAX_AGE_HOURS}h)\n"
                f"   The remote is rejecting copies, or the sync sidecar stopped."
            )
        elif r["status"] == "MISSING":
            offsite_line = (
                "🔴 *Off-site sync has never succeeded* — a remote is configured "
                "but no copy has landed."
            )
        else:
            offsite_line = "➖ Off-site: not configured (`make backup-remote`)"

        lines = [
            "*Bot health*",
            f"{'✅' if db_ok else '🔴'} Database: {'ok' if db_ok else 'FAILING'}",
            backup_line,
            offsite_line,
            _audit_line(private=getattr(message.chat, "type", "") == "private"),
        ]
        lines.extend(_uptime_lines())
        try:
            from services import traffic
            lines.append("📈 " + traffic.summary_line())
        except Exception:
            logging.exception("/health traffic line failed")
        try:
            from services import app_usage
            from bot_state import _esc_md
            lines.extend(_esc_md(x) for x in app_usage.owner_lines())   # group names are free text
        except Exception:
            logging.exception("/health app usage lines failed")
        await bot.send_message(cid, "\n".join(lines), parse_mode="Markdown")
    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/broadcast" and message.from_user.id in ADMINS)
async def broadcast(message):
    if len(message.text.split(" ")) < 2:
        await bot.send_message(message.chat.id, "Message is missing")
        return

    broadcast_text = " ".join(message.text.split(" ")[1:])
    from identity_space import is_local_chat
    chat_ids = [c for c in get_all_chat_ids() if not is_local_chat(c)]   # web-only groups have no chat
    if not chat_ids:
        await bot.send_message(message.chat.id, "No chats found to broadcast to.")
        return

    success, failed = 0, 0
    for chat_id in chat_ids:
        try:
            await bot.send_message(chat_id, broadcast_text)
            success += 1
        except Exception as e:
            logging.warning(f"[broadcast] Failed to send to chat {chat_id}: {e}")
            failed += 1

    await bot.send_message(message.chat.id, f"Broadcast complete. Sent: {success}, Failed: {failed}")


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/timezone")
@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/tz")
async def config_timezone(message):
    try:
        msg = message.text
        cid = message.chat.id

        if len(msg.split(" ")) < 2:
            # Telegram's Bot API has no concept of a group's location or
            # timezone at all — there's nothing to auto-detect from a
            # command. A browser, on the other hand, always knows its own
            # timezone, so point admins at the group web page's one-tap
            # detect button instead of making them guess an IANA string.
            base = os.environ.get("WEB_BASE_URL", "").rstrip("/")
            current = manager.get_chat(cid).get("timezone", "Asia/Kolkata")
            text = (
                f"Current timezone: <b>{current}</b>\n\n"
                "Not sure what to set it to? Telegram doesn't expose your group's "
                "location, so I can't auto-detect it here — but your browser knows "
                "its own timezone.\n\n"
                "Or set it directly: <code>/timezone Asia/Kolkata</code>"
            )
            markup = None
            if base:
                group_token = get_group_web_token(cid)
                markup = InlineKeyboardMarkup()
                markup.add(InlineKeyboardButton(
                    "📍 Detect timezone on the group page",
                    url=f"{base}/web/group/{group_token}",
                ))
            await bot.send_message(cid, text, parse_mode="HTML", reply_markup=markup)
            return
        # Viewing stays open; changing it is an admin action. The timezone
        # shifts every scheduled start and auto-close in the group, and the
        # web page's settings PATCH already required a web admin — the bot
        # was the one surface where any member could move them.
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can change the group's timezone.")
        if len(msg.split(" ")[1].split("/")) < 2:
            raise parameterMissing("The correct format is: /timezone continent/country or continent/state")

        manager.get_chat(cid)
        response = auto_complete_timezone(" ".join(msg.split(" ")[1:]))

        if response is not None:
            settings_svc.set_timezone(cid, response, message.from_user.id, message.from_user.first_name)
            await bot.send_message(cid, f"Your timezone has been set to {response}")
        else:
            await bot.send_message(cid, f"Given timezone is invalid , check this <a href='https://gist.github.com/heyalexej/8bf688fd67d7199be4a1682b3eec7568'>website</a>", parse_mode='HTML')

    except Exception as e:
        from bot_state import _USER_FACING_EXCEPTIONS
        if not isinstance(e, _USER_FACING_EXCEPTIONS):
            logging.exception("[config_timezone] Unexpected error")
        await reply_error(message, e)


# One reader/renderer for /version, the web page and the post-deploy
# announcement: services/release_notes.py.
from services.release_notes import format_release as _format_release  # noqa: E402


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/version")
@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/v")
@guarded
async def version_command(message):
    from services.release_notes import ReleaseUnavailable, live_release
    try:
        version = live_release()
    except ReleaseUnavailable:
        logging.exception("[version_command] version.json unavailable")
        await bot.send_message(message.chat.id, "Version information is currently unavailable.")
        return
    if version is None:
        logging.warning("[version_command] No deployed version found in version.json")
        await bot.send_message(message.chat.id, "No released version information found.")
        return
    await bot.send_message(message.chat.id, _format_release(version))


@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/rollcalls")
@bot.message_handler(func=lambda message: message.text.lower().split("@")[0].split(" ")[0] == "/r")
@guarded
async def show_reminders(message):
    cid = message.chat.id
    rollcalls = manager.get_rollcalls(cid)

    if len(rollcalls) == 0:
        await bot.send_message(cid, "Rollcall list is empty")
        return

    for rollcall in rollcalls:
        id = rollcalls.index(rollcall) + 1
        await send_long(cid, f"Rollcall number {id}\n\n" + rollcall.allList().replace("__RCID__", str(id)))
