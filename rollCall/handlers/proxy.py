"""
Proxy handlers: /set_in_for (/sif), /set_out_for (/sof), /set_maybe_for (/smf)

Thin Telegram adapters over services/proxy.py:
  1. Parse message (name, comment, ::N suffix)
  2. Ghost reconfirmation check (Telegram inline-button UI)
  3. Call proxy service
  4. Format result → send Telegram messages
  5. Update panel
"""
from datetime import datetime

import db
from bot_state import (
    bot, _pending_proxy_add, _prune_pending,
    _esc_md,
    best_effort, reply_error,
)
from exceptions import (
    rollCallNotStarted, insufficientPermissions, parameterMissing, incorrectParameter,
    guestNameNeeded,
)
from functions import admin_rights, roll_call_not_started
from handlers.promotion import announce_one
from rollcall_manager import manager
from services import proxy as proxy_svc
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from utils.text import callback_key


def _proxy_line(name: str, label: str, result: dict) -> str:
    """Same shape as a member's vote: "Raju → IN for 'Sunday' (ID: 1)"."""
    if result.get("note_only"):
        from handlers.voting import _note_line
        return _note_line(name, label, result, md=False)
    return f"{name} → {label} for '{result['rollcall']['title']}' (ID: {result['rc_number_1based']})"


def _shown(proxy_name: str, result: dict) -> str:
    """The name to announce: a member's name when '/sif @user' resolved to
    them, else the guest name without a leading '@' — "@x" in a group
    message is a mention, i.e. a ping on every announcement."""
    return result.get("display_name") or proxy_name.lstrip("@") or proxy_name


def _typed(message) -> str:
    """The command as typed, a member picked from Telegram's @ list who has no
    username written as "@<their id>" (services/proxy._member_for_handle).
    Someone the bot doesn't know here keeps the name shown: they are a guest."""
    text = message.text
    for e in getattr(message, "entities", None) or []:
        if e.type == "text_mention" and e.user:
            raw = text.encode("utf-16-le")                       # Telegram counts in UTF-16
            before = raw[:e.offset * 2].decode("utf-16-le")
            if len(before.split()) == 1 and db.is_active_chat_member(message.chat.id, e.user.id):
                return f"{before}@{e.user.id}{raw[(e.offset + e.length) * 2:].decode('utf-16-le')}"
    return text


async def _announce(cid: int, typed: str, label: str, result: dict) -> None:
    """The vote is saved: tell the group, then whoever moved up, then redraw
    the panel. As in handlers/voting.py every send is best_effort (a refused
    one must not read as a failed vote or cost the next step) and the
    rollcall is found by id each time — a send can wait out a rate limit
    while another rollcall closes and this one is renumbered."""
    from handlers.lifecycle import _update_panel
    from handlers.voting import _voted_rollcall, _waitlisted_text
    waiting = result["action"] == "waitlisted"
    if not manager.get_shh_mode(cid):
        name = _shown(typed, result)
        text = (_waitlisted_text(cid, name, result) if waiting and not result.get("note_only")
                else _proxy_line(name, "WAITING" if waiting else label, result))
        await best_effort(bot.send_message(cid, text), "vote announcement", cid)
    if result.get("promoted"):
        idx, rc = _voted_rollcall(cid, result)
        await best_effort(announce_one(cid, result["promoted"], result["rollcall"]["title"],
                                       result["rc_number_1based"] if idx is None else idx + 1, rc),
                          "promotion notice", cid)
    idx, rc = _voted_rollcall(cid, result)
    if rc:
        await best_effort(_update_panel(cid, idx + 1, rc), "panel refresh", cid)


def _parse_proxy_args(text: str) -> tuple[int, str, str]:
    """Return (rc_number_0based, proxy_name, comment)."""
    parts = text.split()
    rc_number = 0
    if len(parts) > 1 and "::" in parts[-1]:
        try:
            rc_number = int(parts[-1].replace("::", "")) - 1
            parts = parts[:-1]
        except ValueError:
            raise incorrectParameter("The rollcall number must be a positive integer")
    if len(parts) < 2:
        raise parameterMissing("Add the person's name after the command — e.g. /sif Raju or /sof Raju.")
    proxy_name = parts[1]
    comment = " ".join(parts[2:]) if len(parts) > 2 else ""
    return rc_number, proxy_name, comment


@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/set_in_for")
@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/sif")
async def set_in_for(message):
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")

        cid = message.chat.id
        rc_number, proxy_name, comment = _parse_proxy_args(_typed(message))

        proxy_svc.check_guest_name(cid, proxy_name, rc_number)

        # Ghost reconfirmation for proxy (Telegram inline-button UI)
        reconf = proxy_svc.check_proxy_ghost_reconfirmation_needed(cid, proxy_name)
        if reconf["needed"]:
            _prune_pending(_pending_proxy_add)
            rc = manager.get_rollcall(cid, rc_number)
            from services.common import rc_db_id
            _pending_proxy_add[(cid, message.from_user.id, proxy_name)] = {
                "comment": comment,
                "rc_db_id": rc_db_id(rc) if rc is not None else None,
                "_ts": datetime.now().timestamp(),
            }
            rc_title = rc.title if rc else ""
            markup = InlineKeyboardMarkup(row_width=2)
            markup.add(
                InlineKeyboardButton("✅ Yes, add anyway", callback_data=f"proxy_add_{rc_number}_{callback_key(proxy_name)}"),
                InlineKeyboardButton("❌ Cancel", callback_data=f"proxy_cancel_{rc_number}_{callback_key(proxy_name)}"),
            )
            await bot.send_message(
                cid,
                f"👻 *Warning:* *{_esc_md(proxy_name)}* has ghosted *{reconf['ghost_count']}* session(s) before.\n"
                f"⚠️ Absent Limit: *{reconf['absent_limit']}*\n\n"
                f"Still add to *{_esc_md(rc_title)}*?",
                parse_mode="Markdown",
                reply_markup=markup,
            )
            return

        result = await proxy_svc.set_in_for(
            cid, message.from_user.id, message.from_user.first_name,
            proxy_name, comment, rc_number, allow_member=True,   # admin-only command
        )

        await _announce(cid, proxy_name, "IN", result)

    except guestNameNeeded as e:
        await reply_error(message, e.on_telegram("/sif"))
    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/set_out_for")
@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/sof")
async def set_out_for(message):
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")

        cid = message.chat.id
        rc_number, proxy_name, comment = _parse_proxy_args(_typed(message))

        result = await proxy_svc.set_out_for(
            cid, message.from_user.id, message.from_user.first_name,
            proxy_name, comment, rc_number, allow_member=True,   # admin-only command
        )

        await _announce(cid, proxy_name, "OUT", result)

    except guestNameNeeded as e:
        await reply_error(message, e.on_telegram("/sof"))
    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/set_maybe_for")
@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/smf")
async def set_maybe_for(message):
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")

        cid = message.chat.id
        rc_number, proxy_name, comment = _parse_proxy_args(_typed(message))

        result = await proxy_svc.set_maybe_for(
            cid, message.from_user.id, message.from_user.first_name,
            proxy_name, comment, rc_number, allow_member=True,   # admin-only command
        )

        await _announce(cid, proxy_name, "MAYBE", result)

    except guestNameNeeded as e:
        await reply_error(message, e.on_telegram("/smf"))
    except Exception as e:
        await reply_error(message, e)
