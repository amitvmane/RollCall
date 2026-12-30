"""
Voting handlers: /in, /out, /maybe

Each handler is now a thin Telegram adapter over services/voting.py:
  1. Parse message text + ::N suffix
  2. Ghost-reconfirmation check (Telegram-specific UI — inline buttons)
  3. Call voting service (business logic lives there)
  4. Format service result → send Telegram message
  5. Update panel
"""
from utils.tasks import spawn as _spawn
from datetime import datetime

from bot_state import (
    bot, _pending_live, _pending_reconf, _is_rate_limited, _get_display_name, best_effort,
    format_mention_with_name_md, voter_name_md, _esc_md,
    warn_no_username, reply_error,
)
from exceptions import rollCallNotStarted, incorrectParameter, rateLimited
from functions import roll_call_not_started
from rollcall_manager import manager
from handlers.promotion import announce_one
from services import voting as vote_svc
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton


def _parse_rc_and_comment(text: str) -> tuple[int, str]:
    """Return (rc_number_0based, comment) from a command text like '/in hi ::2'."""
    parts = text.split()
    rc_number = 0
    if parts and "::" in parts[-1]:
        try:
            rc_number = int(parts[-1].replace("::", "")) - 1
            parts = parts[:-1]
        except ValueError:
            raise incorrectParameter("The rollcall number must be a positive integer")
    comment = " ".join(parts[1:]) if len(parts) > 1 else ""
    return rc_number, comment


def _voted_rollcall(cid, result):
    """(0-based index, rollcall) the vote landed in, found by db id NOW —
    or (None, None) if it has closed since.

    Not by the position the vote was saved at: the confirmation sent in
    between can wait out a rate limit for seconds, and if another rollcall
    closes meanwhile the positions shift — the old index would then point at
    a different rollcall (or none), and its panel would be redrawn instead.
    """
    from services.common import find_rollcall_index
    idx = find_rollcall_index(cid, (result.get("rollcall") or {}).get("id"), manager)
    return (idx, manager.get_rollcall(cid, idx)) if idx is not None else (None, None)



def _waitlisted_text(cid: int, name: str, result: dict) -> str:
    """'Name → WAITING for 'Title' (ID: n) — IN is full (9/9), added to the
    waitlist.' Named like
    every other vote line; the rollcall found by id (_voted_rollcall)."""
    from services.common import rollcall_name
    idx, rc = _voted_rollcall(cid, result)
    if rc is None:
        return f"{name} → WAITING — IN is full, added to the waitlist."
    return (f"{name} → WAITING for {rollcall_name(rc, idx + 1)} — IN is full "
            f"({len(rc.inList)}/{rc.inListLimit}), added to the waitlist.")


def _note_line(who: str, label: str, result: dict, md: bool = True) -> str:
    """Already in that list and only the note changed: say that — it used to
    read "→ IN for …" as if they had just joined. ``who`` is ready to print
    (Markdown-safe when ``md``)."""
    esc = _esc_md if md else (lambda t: t)
    note = (result.get("user") or {}).get("comment") or ""
    title = esc(result["rollcall"]["title"])
    tail = f"note: {esc(note)}" if note else "note cleared"
    return f"📝 {who} is still {label} for '{title}' (ID: {result['rc_number_1based']}) — {tail}"


def _vote_line(who_md: str, label: str, result: dict) -> str:
    """One shape for every vote announcement, typed or tapped:
    "@bob (Bob) → IN for 'Sunday Football' (ID: 1)" — what the panel
    buttons already said. Typed votes said "is now IN!" without naming
    the rollcall. ``who_md`` is already Markdown-safe."""
    if result.get("note_only"):
        return _note_line(who_md, label, result)
    title = _esc_md(result["rollcall"]["title"])
    return f"{who_md} → {label} for '{title}' (ID: {result['rc_number_1based']})"


@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/in")
async def in_user(message):
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")
        if _is_rate_limited(message.chat.id, message.from_user.id):
            raise rateLimited("You're voting too fast — please wait a moment and try again.")

        cid = message.chat.id
        rc_number, comment = _parse_rc_and_comment(message.text)
        user_id = message.from_user.id
        display_name = _get_display_name(message.from_user)
        username = message.from_user.username or None

        if not username:
            _spawn(warn_no_username(cid, display_name))

        from db import upsert_chat_member as _upsert
        _upsert(cid, user_id, display_name, username)

        # Ghost reconfirmation (Telegram-specific UI — inline buttons)
        reconf = vote_svc.check_ghost_reconfirmation_needed(cid, user_id, rc_number)
        if reconf["needed"]:
            rc = manager.get_rollcall(cid, rc_number)
            from services.common import rc_db_id
            rc_id = rc_db_id(rc) if rc is not None else None
            # One question per game: an unanswered one about another game
            # must not block voting on this one.
            key = (cid, user_id, rc_id)
            if _pending_live(_pending_reconf, key):
                # Silence here read as the bot ignoring them.
                await bot.send_message(
                    cid,
                    f"{display_name}, you already have a confirmation waiting — "
                    "tap ✅ or ❌ on the earlier message.",
                )
                return
            _pending_reconf[key] = {
                "rc_number": rc_number,
                "rc_db_id": rc_id,
                "comment": comment,
                "_ts": datetime.now().timestamp(),
            }
            rc_title = reconf["rollcall_title"]
            from handlers.lifecycle import reconf_callback
            markup = InlineKeyboardMarkup(row_width=2)
            markup.add(
                InlineKeyboardButton("✅ Yes, I'll be there!", callback_data=reconf_callback("in", rc_number, user_id, rc_id)),
                InlineKeyboardButton("❌ I'm out", callback_data=reconf_callback("out", rc_number, user_id, rc_id)),
            )
            sent = await best_effort(bot.send_message(
                cid,
                f"👻 *Warning:* [​](tg://user?id={user_id}){_esc_md(display_name)}, "
                f"you've ghosted *{reconf['ghost_count']}* session(s) before.\n"
                f"⚠️ Absent Limit: *{reconf['absent_limit']}*\n\n"
                f"Are you committing to be at *{_esc_md(rc_title)}*?",
                parse_mode="Markdown",
                reply_markup=markup,
            ), "ghost confirmation", cid)
            if not sent:
                _pending_reconf.pop(key, None)   # nothing to tap: let them ask again
            return

        # Business logic via service
        result = await vote_svc.vote_in(cid, user_id, display_name, username, comment, rc_number)

        # Format response
        # Saved. From here on every Telegram call is best_effort: a refused
        # reply must not be reported to the voter as a failed vote.
        if result["action"] == "waitlisted" and result.get("note_only"):
            if not manager.get_shh_mode(cid):
                from models import User
                u = User(result["user"]["name"], username, user_id, [])
                await best_effort(bot.send_message(
                    cid, _note_line(voter_name_md(u), "WAITING", result),
                    parse_mode="Markdown"), "waitlist note", cid)
        elif result["action"] == "waitlisted":
            if not manager.get_shh_mode(cid):
                await best_effort(bot.send_message(
                    cid, _waitlisted_text(cid, result["user"]["name"], result)),
                    "waitlist notice", cid)
        elif result["action"] == "added":
            if not manager.get_shh_mode(cid):
                from models import User
                u = User(result["user"]["name"], username, user_id, [])
                await best_effort(bot.send_message(
                    cid,
                    _vote_line(voter_name_md(u), "IN", result),
                    parse_mode="Markdown",
                ), "IN announcement", cid)

        from handlers.lifecycle import _update_panel
        idx, rc = _voted_rollcall(cid, result)
        if rc:
            await best_effort(_update_panel(cid, idx + 1, rc), "panel refresh", cid)

    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/out")
async def out_user(message):
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")
        if _is_rate_limited(message.chat.id, message.from_user.id):
            raise rateLimited("You're voting too fast — please wait a moment and try again.")

        cid = message.chat.id
        rc_number, comment = _parse_rc_and_comment(message.text)
        user_id = message.from_user.id
        display_name = _get_display_name(message.from_user)
        username = message.from_user.username or None

        if not username:
            _spawn(warn_no_username(cid, display_name))

        result = await vote_svc.vote_out(cid, user_id, display_name, username, comment, rc_number)

        rc_title = result["rollcall"]["title"]
        rc_number_1based = result["rc_number_1based"]

        # Announce promotion if someone moved waitlist→IN
        # The voter's own change and any promotion it caused are two separate
        # announcements, not an either/or. This was an if/else: whenever a vote
        # freed a slot, the group was told who moved UP but never who moved
        # out — the state change that caused it vanished. The panel buttons
        # always got this right, so the same action announced differently
        # depending on whether it came from a command or a tap.
        if not manager.get_shh_mode(cid) and result["action"] != "already":
            from models import User
            u = User(result["user"]["name"], username, user_id, [])
            await best_effort(bot.send_message(
                cid, _vote_line(voter_name_md(u), "OUT", result),
                parse_mode="Markdown",
            ), "OUT announcement", cid)

        idx, rc = _voted_rollcall(cid, result)
        if result["promoted"]:
            await best_effort(announce_one(cid, result["promoted"], rc_title, rc_number_1based, rc),
                              "promotion notice", cid)

        from handlers.lifecycle import _update_panel
        idx, rc = _voted_rollcall(cid, result)
        if rc:
            await best_effort(_update_panel(cid, idx + 1, rc), "panel refresh", cid)

    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/maybe")
async def maybe_user(message):
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")
        if _is_rate_limited(message.chat.id, message.from_user.id):
            raise rateLimited("You're voting too fast — please wait a moment and try again.")

        cid = message.chat.id
        rc_number, comment = _parse_rc_and_comment(message.text)
        user_id = message.from_user.id
        display_name = _get_display_name(message.from_user)
        username = message.from_user.username or None

        if not username:
            _spawn(warn_no_username(cid, display_name))

        result = await vote_svc.vote_maybe(cid, user_id, display_name, username, comment, rc_number)

        rc_title = result["rollcall"]["title"]
        rc_number_1based = result["rc_number_1based"]

        # The voter's own change and any promotion it caused are two separate
        # announcements, not an either/or. This was an if/else: whenever a vote
        # freed a slot, the group was told who moved UP but never who moved
        # out — the state change that caused it vanished. The panel buttons
        # always got this right, so the same action announced differently
        # depending on whether it came from a command or a tap.
        if not manager.get_shh_mode(cid):
            from models import User
            u = User(result["user"]["name"], username, user_id, [])
            await best_effort(bot.send_message(
                cid,
                _vote_line(voter_name_md(u), "MAYBE", result),
                parse_mode="Markdown",
            ), "MAYBE announcement", cid)

        idx, rc = _voted_rollcall(cid, result)
        if result["promoted"]:
            await best_effort(announce_one(cid, result["promoted"], rc_title, rc_number_1based, rc),
                              "promotion notice", cid)

        from handlers.lifecycle import _update_panel
        idx, rc = _voted_rollcall(cid, result)
        if rc:
            await best_effort(_update_panel(cid, idx + 1, rc), "panel refresh", cid)

    except Exception as e:
        await reply_error(message, e)
