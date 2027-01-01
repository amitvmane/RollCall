"""
Dues & Treasury handlers.

Commands (all admin-only unless noted):
  /settle_dues [subsidy] [::N]
  /mark_penalty tier_name player_name
  /waive name amount [reason]
  /set_collector name [paid] [::N]
  /mark_paid /paid name [amount]      — admin OR designated collector
  /reimburse name amount [reason]
  /add_adhoc name
  /cancel_game_dues [::N]
  /my_dues /md                        — user-scoped, own balance only
  /dues                               — admin: full group ledger
  /fund                               — all: fund balance
  /fund_history /fh [page|month]      — all: fund history paginated, or last month's statement
  /log_expense /le amount description
  /fund_topup amount [description]
  /remind_dues
  /penalties                          — list defined penalty tiers
  /add_penalty name amount [description]
  /remove_penalty name
  /set_upi vpa@bank
  /set_round_step step
  /enable_dues / /disable_dues

Ledger mutation announcements always post, even in shh mode (durability).
"""
from utils.tasks import spawn as _spawn
import asyncio
import logging
import re
from datetime import datetime

import db as _db
from bot_state import (
    best_effort, bot, reply_error, _log_task_exc, send_md_fallback, _esc_md,
    safe_edit_markup, safe_edit_text, _pending_subsidy_input, _prune_pending,
    _pending_live, is_chat_admin, markup_sig,
)
from exceptions import (
    duesGameAlreadyClosed, duesNothingToClose, duesTooMuch,
    incorrectParameter, insufficientPermissions, parameterMissing, staleAmount,
)
from functions import admin_rights
from rollcall_manager import manager
from services import dues as dues_svc
from services import rollcalls as rollcalls_svc
from services.common import find_rollcall_index
from utils.text import parse_rc_suffix as _parse_rc_suffix, split_for_telegram
from handlers.lifecycle import _post_end_cleanup
import money as _money
from handlers import dues_hub as _hub


def _require_dues_enabled(cid: int) -> None:
    """Raise if Dues & Treasury is not enabled for this chat."""
    chat = _db.get_or_create_chat(cid)
    if not chat.get("dues_enabled"):
        raise insufficientPermissions(
            "Dues & Treasury is not enabled for this group.\n"
            "An admin can enable it with /enable_dues."
        )


def _cmd(text: str) -> str:
    """Extract the bare command name from a message (strips /cmd@botname prefix).

    Splits on ANY whitespace, not just " ". A multi-line message such as

        /import_dues
        Alice 300

    left the newline attached to the first token under the old split(" "),
    yielding "/import_dues\\nalice" — which matched no handler at all, so the
    bot replied nothing and logged nothing. Latent for every command in this
    module, not just the multi-line ones; surfaced by the /import_dues
    functional scenarios.
    """
    parts = (text or "").split()
    return parts[0].split("@")[0].lower() if parts else ""


def _parse_args(text: str) -> list[str]:
    """Split message into args, stripping the command prefix."""
    return text.split()[1:]


# _parse_rc_suffix moved to utils.text.parse_rc_suffix (shared with
# handlers/admin.py and handlers/lists.py) — re-imported under the old name
# below so the rest of this file's call sites are unchanged.


# ── /settle_dues ─────────────────────────────────────────────────────────────
#
# Guided flow (no args, the common case): resolve a target game → a 0-IN
# game offers cancel/skip instead of a financial split → the penalty panel
# opens scoped to that game → tapping "Done" there hands off to the
# confirm/subsidy card below → tapping a subsidy preset (or replying with a
# custom amount) performs the actual close.
#
# The explicit-args form (/settle_dues <subsidy> [::N]) is a deliberate fast
# path that skips all of the above — direct close, no penalty panel, no
# confirm card — unchanged from before this flow existed.

def _fmt_unsettled_label(game: dict) -> str:
    title = game.get("title") or f"game #{game['id']}"
    ended = str(game.get("ended_at") or "")[:10]
    label = f"📋 {title}" + (f" — {ended}" if ended else "")
    return label[:64]


async def _send_unsettled_picker(cid: int) -> None:
    await _hub.show(cid, None, "pick")


# (cid, rollcall_id) → message_id of the pinned settle nudge, so it can be
# unpinned and de-buttoned once the game is actually settled. In-memory only:
# after a restart a stale pin just stays until an admin unpins it by hand —
# harmless, and the nudge's button still works (it re-reads DB state).
_settle_nudge_msgs: dict[tuple[int, int], int] = {}


async def send_settle_nudge(cid: int, rollcall_id: int, title: str = "") -> None:
    """Persistent 'books still open' nudge after a dues-enabled game ends:
    a Settle-now button plus a best-effort silent pin, so the reminder can't
    scroll away like the old one-line text did."""
    total = len(dues_svc.list_unsettled_games(cid)["games"])
    lines = ["💰 Game over — dues to settle." if not title
             else f"💰 *{_esc_md(title)}* is over — dues to settle."]
    if total > 1:
        lines.append(f"⚠️ {total} games are now waiting to be settled.")
    from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(InlineKeyboardButton("💰 Settle now", callback_data=f"settle_now:{rollcall_id}"))
    sent = await bot.send_message(cid, "\n".join(lines), parse_mode="Markdown", reply_markup=markup)
    _settle_nudge_msgs[(cid, rollcall_id)] = sent.message_id
    try:
        await bot.pin_chat_message(cid, sent.message_id, disable_notification=True)
    except Exception:
        pass  # bot lacks pin rights — the button message alone still stands out


@bot.message_handler(content_types=["pinned_message"])
async def tidy_pin_notice(message):
    """Telegram adds "… pinned a message" under every pin — one more message
    after each game. Ours (the settle reminder) is removed where the bot may
    delete messages; anyone else's pin is left alone."""
    try:
        pinned = getattr(message.pinned_message, "message_id", None)
        if any(c == message.chat.id and m == pinned for (c, _rc), m in _settle_nudge_msgs.items()):
            await bot.delete_message(message.chat.id, message.message_id)
    except Exception as e:
        logging.info("pin notice not removed in chat %s: %s", message.chat.id, e)


async def _clear_settle_nudge(cid: int, rollcall_id: int) -> None:
    """Unpin and de-button the nudge once its game is settled (best-effort)."""
    mid = _settle_nudge_msgs.pop((cid, rollcall_id), None)
    if mid is None:
        return
    try:
        await bot.unpin_chat_message(cid, mid)
    except Exception:
        pass
    from telebot.types import InlineKeyboardMarkup
    await safe_edit_markup(cid, mid, InlineKeyboardMarkup())


async def _settle_admin_ok(call) -> bool:
    """Shared admin gate for every /settle_dues inline button — financial
    writes, same pattern as the penalty panel / collector picker."""
    cid = call.message.chat.id
    if await is_chat_admin(cid, call.from_user.id):
        return True
    await bot.answer_callback_query(
        call.id, "⛔ Only admins can settle dues", show_alert=True
    )
    return False


async def _own_game_or_refuse(call, cid: int, rollcall_id: int):
    """The rollcall row a settle button names, if it is THIS chat's game.

    The id comes from the button's callback data, which Telegram relays
    without checking it against the buttons that were actually posted. The
    money writes already refuse another chat's game inside the service;
    this stops the steps BEFORE them — the title, the player list and the
    penalty panel — from being opened on one (see db.get_rollcall_in_chat).
    Answers the tap and returns None when it isn't.
    """
    row = _db.get_rollcall_in_chat(rollcall_id, cid)
    if row is None:
        await bot.answer_callback_query(
            call.id, "That game isn't part of this group.", show_alert=True)
    return row


async def _finish_settle_dues(cid: int, result: dict, rc_idx_fallback: int = 0, mid: int | None = None) -> None:
    """What follows a settle, on Telegram and the web: ONE post — the sums,
    who still owes, and the buttons to pay (payment_panel). It was five: the
    sums, a QR, a picture, the list and a note of the games left. The QR is a
    button under it now, the picture is under /dues → Money → Settled games.
    mid — the /dues message it was settled in: it says so, and offers the
    next game."""
    await _clear_settle_nudge(cid, result.get("rollcall_id"))
    if mid is not None:
        await best_effort(_hub.show(cid, mid, "done", result.get("rollcall_id")), "settled card", cid)
    posted = False
    if not manager.get_shh_mode(cid):
        try:
            from handlers.payment_panel import send_payment_panel
            await send_payment_panel(cid, game=result["rollcall_id"])
            posted = True
        except Exception:
            logging.exception("settle post with the list failed for chat %s", cid)
    if not posted:      # shh, or the list failed: the financial record is always posted
        await _post_saved(cid, result["announcement"])

    # If an active rollcall was ended, run the standard post-end cleanup
    end_res = result.get("end_result")
    if end_res:
        await _post_end_cleanup(
            cid,
            end_res.get("rc_number_ended_1based", rc_idx_fallback + 1),
            end_res,
            rc_title=result.get("title", ""),
            settle_nudge=False,
        )


# ── Zero-IN games: dismiss without a financial split ──────────────────────────

@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("settle_now:"))
async def settle_now_callback(call):
    """Settle-now button on the persistent post-end nudge — same entry as a
    bare /settle_dues, but pre-scoped to the game the nudge was posted for."""
    try:
        cid = call.message.chat.id
        if not await _settle_admin_ok(call):
            return
        rollcall_id = int(call.data.split(":", 1)[1])
        row = await _own_game_or_refuse(call, cid, rollcall_id)
        if row is None:
            return
        if not _db.get_or_create_chat(cid).get("dues_enabled"):
            # Nudge pinned before /disable_dues — its button must not keep
            # opening the settle flow while dues is off.
            await bot.answer_callback_query(
                call.id, "Dues is disabled for this group (/enable_dues to turn it back on).",
                show_alert=True,
            )
            return
        await bot.answer_callback_query(call.id)
        if _db.get_game_closure(rollcall_id):
            # Someone settled it while the nudge sat pinned.
            await _clear_settle_nudge(cid, rollcall_id)
            from telebot.types import InlineKeyboardMarkup
            await safe_edit_markup(cid, call.message.message_id, InlineKeyboardMarkup())
            await bot.send_message(cid, "✅ Already settled — books are closed for this game.")
            return
        # In the reminder itself: one message from "game over" to "settled".
        await _begin_settlement(cid, rollcall_id, row.get("title") or "<Empty>", mid=call.message.message_id)
    except Exception as exc:
        logging.exception("settle_now_callback error")
        await reply_error(call.message, exc)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("settle_empty:"))
async def settle_empty_callback(call):
    try:
        cid = call.message.chat.id
        if not await _settle_admin_ok(call):
            return
        rollcall_id = int(call.data.split(":", 1)[1])
        await bot.answer_callback_query(call.id, "Cancelling…")

        async with manager.get_chat_write_lock(cid):
            result = dues_svc.close_empty_game(
                cid, rollcall_id,
                call.from_user.id,
                call.from_user.first_name or call.from_user.username or "Admin",
            )

        await _clear_settle_nudge(cid, rollcall_id)
        await _hub.show(cid, call.message.message_id, "done", rollcall_id)
        await _post_saved(cid, result["announcement"])
    except Exception as exc:
        logging.exception("settle_empty_callback error")
        await reply_error(call.message, exc)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("settle_skip:"))
async def settle_skip_callback(call):
    try:
        cid = call.message.chat.id
        if not await _settle_admin_ok(call):
            return
        await bot.answer_callback_query(call.id, "Skipped — still to settle")
        await _hub.show(cid, call.message.message_id, "home")
    except Exception as exc:
        logging.exception("settle_skip_callback error")
        await reply_error(call.message, exc)


# ── Guided resolve → penalty panel handoff ────────────────────────────────────

async def _begin_settlement(cid: int, rollcall_id: int, title: str, mid: int | None = None) -> None:
    """Entry point once a settle target is resolved (freshly ended or already
    sitting unsettled — this function re-reads current state either way, so
    it doesn't need to know which). A 0-IN game gets the cancel/skip card;
    otherwise the penalty panel opens scoped to this game, and its "Done"
    button hands off to the confirm/subsidy card (see handlers.penalty_panel's
    pen_d branch)."""
    # Every caller resolves the game inside this chat first; checked again
    # here because what follows lists the game's players and can close its
    # no-show review, and neither may ever happen to another chat's game.
    row = _db.get_rollcall_in_chat(rollcall_id, cid)
    if row is None:
        logging.warning("settlement refused: rollcall %s is not chat %s's", rollcall_id, cid)
        return

    title = dues_svc.game_name(cid, title, rollcall_id)
    in_users = _db.get_rollcall_in_users(rollcall_id)
    if not in_users:
        await _hub.show(cid, mid, "card", rollcall_id)
        return

    ghost_eligible = bool(
        manager.get_ghost_tracking_enabled(cid) and not row.get("absent_marked")
    )
    from handlers.penalty_panel import send_penalty_panel
    opened = await send_penalty_panel(cid, rollcall_id, title, ghost_eligible=ghost_eligible, mid=mid)
    if not opened:
        # No panel (no tiers configured, or nobody to mark) means no Done tap
        # will ever fire — continue straight to the confirm/subsidy card so
        # the guided flow doesn't silently dead-end here.
        await show_settle_confirm(cid, rollcall_id, title, mid=mid)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("settle_pen:"))
async def settle_penalties_callback(call):
    """⚠️ Edit penalties on the settle card: back to the penalty panel, in
    the same message — charge someone missed, take a wrong one off."""
    try:
        cid = call.message.chat.id
        if not await _settle_admin_ok(call):
            return
        rollcall_id = int(call.data.split(":", 1)[1])
        row = await _own_game_or_refuse(call, cid, rollcall_id)
        if row is None:
            return
        if _db.get_game_closure(rollcall_id) is not None:
            await bot.answer_callback_query(call.id, "This game is already settled.", show_alert=True)
            return
        await bot.answer_callback_query(call.id)
        await _begin_settlement(cid, rollcall_id, row.get("title") or "<Empty>", mid=call.message.message_id)
    except Exception as exc:
        logging.exception("settle_penalties_callback error")
        await reply_error(call.message, exc)


# ── Confirm / subsidy card ─────────────────────────────────────────────────────

async def show_settle_confirm(cid: int, rollcall_id: int, title: str, mid: int | None = None) -> None:
    """The check card after penalty marking: the cost, the split, who
    collects and where the money goes, then Settle (dues_hub._card)."""
    await _hub.show(cid, mid, "card", rollcall_id)


async def _post_saved(cid: int, text: str) -> None:
    """Post what was just recorded. If Telegram won't take it, the admin hears
    that it IS saved: "something went wrong" here got the same expense or
    payment entered a second time."""
    try:
        await send_md_fallback(cid, text)
    except Exception:
        logging.exception("saved, not posted (chat=%s): %s", cid, text)
        await best_effort(bot.send_message(
            cid, "✅ Saved, but the message about it could not be posted. No need to enter it again."),
            "saved note", cid)


def _btn_amount(cid: int, amount: int) -> str:
    """An amount inside a button. "p" says paise: a button sent before ₹ had
    them carries whole rupees and must not be read as paise."""
    return f"{amount}p" if _money.in_paise(cid) else str(amount)


def _read_btn_amount(cid: int, text: str) -> int:
    if text.endswith("p"):
        return int(text[:-1])
    return int(text) * _money.old_row_scale(cid)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("settle_confirm:"))
async def settle_confirm_callback(call):
    try:
        cid = call.message.chat.id
        if not await _settle_admin_ok(call):
            return
        _, rc_id_s, subsidy_s, *shown = call.data.split(":")
        rollcall_id, subsidy = int(rc_id_s), _read_btn_amount(cid, subsidy_s)
        mid = call.message.message_id
        changed = result = None
        try:
            async with manager.get_chat_write_lock(cid):
                # The button carries the share it showed. Cost, players or fund
                # changed since (the web page, another admin): show it again
                # rather than charge everyone an amount nobody checked.
                if shown:
                    now = dues_svc.game_preview(cid, rollcall_id, subsidy)
                    changed = (now["subsidy"], str(now["per_head"])) != (subsidy, shown[0])
                if not changed:
                    result = await dues_svc.close_game(
                        cid, subsidy=subsidy,
                        admin_uid=call.from_user.id,
                        admin_name=call.from_user.first_name or call.from_user.username or "Admin",
                        target_rollcall_id=rollcall_id,
                    )
        except duesGameAlreadyClosed:
            row = await _own_game_or_refuse(call, cid, rollcall_id)
            if row is not None:         # a second tap, or settled elsewhere
                await bot.answer_callback_query(call.id, "✅ Already settled.")
                await _hub.show(cid, mid, "done", rollcall_id)
            return
        if changed:
            await bot.answer_callback_query(
                call.id, "The amounts changed since this was shown. Check them, then settle.", show_alert=True)
            await _hub.show(cid, mid, "card", rollcall_id)
            return
        _hub.set_draft(cid, rollcall_id, 0)
        await bot.answer_callback_query(call.id, "✅ Settled")
        await _finish_settle_dues(cid, result, mid=mid)
    except Exception as exc:
        logging.exception("settle_confirm_callback error")
        await reply_error(call.message, exc)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith(("settle_fund:", "settle_sub:")))
async def settle_fund_callback(call):
    """🏦 The fund pays part: open the choices, or take one. Nothing is
    charged until Settle — the card shows the new share first."""
    try:
        cid = call.message.chat.id
        if not await _settle_admin_ok(call):
            return
        kind, rc_id_s, *amount = call.data.split(":")
        rollcall_id = int(rc_id_s)
        if await _own_game_or_refuse(call, cid, rollcall_id) is None:
            return
        await bot.answer_callback_query(call.id)
        if kind == "settle_sub":
            _hub.set_draft(cid, rollcall_id, max(0, _read_btn_amount(cid, amount[0])))
        await _hub.show(cid, call.message.message_id, "subsidy" if kind == "settle_fund" else "card", rollcall_id)
    except Exception as exc:
        logging.exception("settle_fund_callback error")
        await reply_error(call.message, exc)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("settle_custom:"))
async def settle_custom_callback(call):
    try:
        cid = call.message.chat.id
        if not await _settle_admin_ok(call):
            return
        rollcall_id = int(call.data.split(":", 1)[1])
        row = await _own_game_or_refuse(call, cid, rollcall_id)
        if row is None:
            return
        title = row.get("title") or "<Empty>"

        mid = call.message.message_id
        await bot.answer_callback_query(call.id)
        await _hub.ask(cid, mid, f"💰 *How much should the fund pay for {_esc_md(title)}?*\n\n"
                             f"Reply here with the amount in {_money.symbol(cid).strip()}, or 0 if players cover it all.", f"setcol_b:{rollcall_id}")
        _prune_pending(_pending_subsidy_input)
        _pending_subsidy_input[(cid, call.from_user.id)] = {
            "rollcall_id": rollcall_id, "title": title, "mid": mid,
            "_ts": datetime.now().timestamp(),
        }
    except Exception as exc:
        logging.exception("settle_custom_callback error")
        await reply_error(call.message, exc)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("settle_fee:"))
async def settle_fee_callback(call):
    """Ask for the ground cost of an ended game (missing or to correct)."""
    try:
        cid = call.message.chat.id
        if not await _settle_admin_ok(call):
            return
        rollcall_id = int(call.data.split(":", 1)[1])
        row = await _own_game_or_refuse(call, cid, rollcall_id)
        if row is None:
            return
        title = row.get("title") or "<Empty>"
        if _db.get_game_closure(rollcall_id) is not None:
            await bot.answer_callback_query(call.id, "Already settled — nothing to change.", show_alert=True)
            return
        mid = call.message.message_id
        await bot.answer_callback_query(call.id)
        await _hub.ask(cid, mid, f"🏟 *What did the ground cost for {_esc_md(title)}?*\n\n"
                             f"Reply here with the total in {_money.symbol(cid).strip()}.", f"setcol_b:{rollcall_id}")
        _prune_pending(_pending_subsidy_input)
        _pending_subsidy_input[(cid, call.from_user.id)] = {
            "rollcall_id": rollcall_id, "title": title, "kind": "fee", "mid": mid,
            "_ts": datetime.now().timestamp(),
        }
    except Exception as exc:
        logging.exception("settle_fee_callback error")
        await reply_error(call.message, exc)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("setcol"))
async def settle_collector_callback(call):
    """The settle card's collector: setcol_l (open the picker),
    setcol:<rc>:<uid> (pick), setcol_paid (toggle 'paid the ground'),
    setcol_b (back to the card). Not posted on every tap: the settled game's
    post names the collector."""
    try:
        cid = call.message.chat.id
        mid = call.message.message_id
        if not await _settle_admin_ok(call):
            return
        kind, _, rest = call.data.partition(":")
        rollcall_id = int(rest.split(":")[0])
        row = await _own_game_or_refuse(call, cid, rollcall_id)
        if row is None:
            return
        title = row.get("title") or "<Empty>"
        if _db.get_game_closure(rollcall_id) is not None:
            await bot.answer_callback_query(call.id, "Already settled — use /set_collector to change it.",
                                            show_alert=True)
            return
        if kind == "setcol_b":
            await bot.answer_callback_query(call.id)
            await show_settle_confirm(cid, rollcall_id, title, mid=mid)
            return
        if kind == "setcol_l":
            await bot.answer_callback_query(call.id)
            await _hub.show(cid, mid, "collector", rollcall_id)
            return
        actor = call.from_user.first_name or call.from_user.username or "Admin"
        if kind == "setcol_paid":
            if not row.get("collector_uid"):
                await bot.answer_callback_query(call.id)
                return
            async with manager.get_chat_write_lock(cid):
                result = dues_svc.set_collector(
                    cid, row.get("collector_name") or "", not row.get("collector_paid_ground"),
                    call.from_user.id, actor, rollcall_id=rollcall_id,
                    known_identity=row["collector_uid"])
        elif kind == "setcol":
            uid = int(rest.split(":")[1])
            if not any(u.get("user_id") == uid and u.get("proxy_name") is None
                       for u in _db.get_rollcall_in_users(rollcall_id)):
                await bot.answer_callback_query(call.id, "They weren't IN for this game.", show_alert=True)
                return
            # Their UPI from the last game they collected for (the same memory
            # /pick_collector offers), so the close post names where to pay.
            # Only for a new pick: tapping the current one keeps this game's address.
            remembered = (_db.get_last_collector_upi(cid, uid)
                          if uid != row.get("collector_uid") and _money.upi_ok(cid) else None)
            async with manager.get_chat_write_lock(cid):
                result = dues_svc.set_collector(
                    cid, "", None, call.from_user.id, actor,
                    rollcall_id=rollcall_id, known_identity=uid,
                    collector_upi=remembered)
        else:
            await bot.answer_callback_query(call.id)
            return
        await bot.answer_callback_query(call.id, f"📦 {result['collector_name']}")
        await _hub.show(cid, mid, "card", rollcall_id)
    except Exception as exc:
        logging.exception("settle_collector_callback error")
        await reply_error(call.message, exc)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("settle_cupi:"))
async def settle_collector_upi_callback(call):
    """💳 Their UPI: where this game's cost is paid (fines go to the fund)."""
    try:
        cid, mid = call.message.chat.id, call.message.message_id
        if not await _settle_admin_ok(call):
            return
        rollcall_id = int(call.data.split(":", 1)[1])
        row = await _own_game_or_refuse(call, cid, rollcall_id)
        if row is None:
            return
        if not row.get("collector_uid") or _db.get_game_closure(rollcall_id) is not None:
            await bot.answer_callback_query(call.id)
            await _hub.show(cid, mid, "card", rollcall_id)
            return
        await bot.answer_callback_query(call.id)
        name = _esc_md(dues_svc.collector_label(cid, row) or "the collector")
        await _hub.ask(cid, mid, f"💳 *Where should players pay {name}?*\n\n"
                                 f"Reply here with {name}'s UPI id, like `name@okbank`. "
                                 "Players will send their share of this game there.\n\n"
                                 "Fines go to the group's fund, as usual.",
                       f"setcol_b:{rollcall_id}")
        _prune_pending(_pending_upi_input)
        _pending_upi_input[(cid, call.from_user.id)] = {
            "which": "collector", "rollcall_id": rollcall_id, "uid": row["collector_uid"], "mid": mid,
            "_ts": datetime.now().timestamp()}
    except Exception as exc:
        logging.exception("settle_collector_upi_callback error")
        await reply_error(call.message, exc)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("settle_cancel:"))
async def settle_cancel_callback(call):
    try:
        cid = call.message.chat.id
        if not await _settle_admin_ok(call):
            return
        await bot.answer_callback_query(call.id, "Cancelled — still to settle")
        await _hub.show(cid, call.message.message_id, "home")
    except Exception as exc:
        logging.exception("settle_cancel_callback error")
        await reply_error(call.message, exc)


def _is_subsidy_reply(m) -> bool:
    return (m.from_user is not None
            and m.text is not None
            and _pending_live(_pending_subsidy_input, (m.chat.id, m.from_user.id))
            and _money.looks_like_amount(m.text.strip()))


@bot.message_handler(func=_is_subsidy_reply)
async def settle_subsidy_reply(message):
    try:
        cid = message.chat.id
        uid = message.from_user.id
        pending = _pending_subsidy_input.get((cid, uid))
        if not pending:
            return
        rollcall_id = pending["rollcall_id"]
        # A typo is answered and the question stays open for the next reply.
        if pending.get("kind") == "fee":
            async with manager.get_chat_write_lock(cid):
                dues_svc.set_game_fee(
                    cid, rollcall_id, message.text.strip(), uid,
                    message.from_user.first_name or message.from_user.username or "Admin")
        else:
            subsidy = _money.parse(cid, message.text.strip(), what="The amount")
            most = dues_svc.game_preview(cid, rollcall_id)["max_subsidy"]
            if not 0 <= subsidy <= most:
                raise incorrectParameter(f"The fund can pay 0 to {_money.fmt(cid, most)} of this game.")
            _hub.set_draft(cid, rollcall_id, subsidy)
        _pending_subsidy_input.pop((cid, uid), None)
        await _hub.show(cid, pending.get("mid"), "card", rollcall_id)
    except Exception as e:
        await reply_error(message, e)


# ── /settle_dues handler ───────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/settle_dues")
async def settle_dues(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /settle_dues")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)

        if not args:
            rollcalls = manager.get_rollcalls(cid)
            if rollcalls:
                # Active rollcall — end it now (same as /erc), then continue
                # the guided flow (zero-IN check → penalty panel → confirm)
                # on the game that was just ended.
                rc = manager.get_rollcall(cid, 0)
                title = rc.title or "<Empty>"
                ended_by = message.from_user.first_name or message.from_user.username or "someone"
                async with manager.get_chat_write_lock(cid):
                    idx = find_rollcall_index(cid, rc.id, manager)
                    if idx is None:
                        raise duesNothingToClose("That rollcall has just ended — run /settle_dues again.")
                    end_result = await rollcalls_svc.end_rollcall(
                        cid, idx,
                        message.from_user.id, message.from_user.first_name,
                        message.from_user.username,
                    )
                # /erc's own finish list says "Ended by X" — this path skips
                # straight to settlement, so without this line it's the one
                # ending with no attribution at all.
                await bot.send_message(cid, f"🏁 *{_esc_md(title)}* ended by {_esc_md(ended_by)}.", parse_mode="Markdown")
                await _post_end_cleanup(
                    cid, end_result["rc_number_ended_1based"], end_result, rc_title=title,
                    settle_nudge=False,
                )
                await _begin_settlement(cid, end_result["rc_db_id"], title)
                return

            unsettled = dues_svc.list_unsettled_games(cid)["games"]
            if not unsettled:
                raise duesNothingToClose(
                    "No game to close. Start and end a rollcall first, or check if it was already closed."
                )
            if len(unsettled) > 1:
                await _send_unsettled_picker(cid)
                return

            game = unsettled[0]
            await _begin_settlement(cid, game["id"], game.get("title") or "<Empty>")
            return

        # Explicit subsidy/::N args — fast path, unchanged: direct close, no
        # penalty panel, no confirm card.
        rc_idx, args = _parse_rc_suffix(args)

        subsidy = 0
        if args:
            subsidy = _money.parse(cid, args[0], what="Subsidy")

        async with manager.get_chat_write_lock(cid):
            result = await dues_svc.close_game(
                cid, subsidy=subsidy,
                admin_uid=message.from_user.id,
                admin_name=message.from_user.first_name or message.from_user.username or "Admin",
                rc_number=rc_idx,
            )

        await _finish_settle_dues(cid, result, rc_idx_fallback=rc_idx)
    except Exception as e:
        await reply_error(message, e)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("settle_pick:"))
async def settle_pick_callback(call):
    try:
        cid = call.message.chat.id
        if not await _settle_admin_ok(call):
            return
        target_id = int(call.data.split(":", 1)[1])
        row = await _own_game_or_refuse(call, cid, target_id)
        if row is None:
            return
        await bot.answer_callback_query(call.id)
        await _begin_settlement(cid, target_id, row.get("title") or "<Empty>", mid=call.message.message_id)
    except Exception as exc:
        logging.exception("settle_pick_callback error")
        await reply_error(call.message, exc)


# ── /mark_penalty ────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/mark_penalty")
async def mark_penalty(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /mark_penalty")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)
        if len(args) < 2:
            raise parameterMissing(
                "Usage: /mark_penalty <tier_name> <player_name>\n"
                "Example: /mark_penalty late_short Alice\n"
                "Use /penalties to see defined tiers."
            )
        tier_name = args[0]
        player_name = " ".join(args[1:])

        async with manager.get_chat_write_lock(cid):
            result = dues_svc.mark_penalty(
                cid, tier_name, player_name,
                message.from_user.id,
                message.from_user.first_name or "Admin",
            )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /waive ────────────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/waive")
async def waive(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /waive")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)
        if len(args) < 2:
            raise parameterMissing("Usage: /waive <name> <amount> [reason]")
        # The amount marks where the name ends — scan from index 1 onward (the
        # name always has at least one token) for the first integer-looking
        # token, so multi-word proxy names (e.g. "Team B") resolve correctly
        # instead of the old fixed args[0]/args[1] split truncating the name.
        amount_idx = next(
            (i for i, tok in enumerate(args) if i > 0 and _money.looks_like_amount(tok)),
            None,
        )
        if amount_idx is None:
            raise incorrectParameter("Add the amount after the name. Example: /waive Alice 75 injured")
        name = " ".join(args[:amount_idx])
        amount = _money.parse(cid, args[amount_idx])
        reason = " ".join(args[amount_idx + 1:])

        async with manager.get_chat_write_lock(cid):
            result = dues_svc.waive(
                cid, name, amount, reason,
                message.from_user.id,
                message.from_user.first_name or "Admin",
            )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /set_collector ────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/set_collector")
async def set_collector(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /set_collector")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)
        rc_idx, args = _parse_rc_suffix(args)
        if not args:
            raise parameterMissing("Usage: /set_collector <name> [paid] [upi@bank] [::N]")

        # Fixed format: <name> [paid] [upi@bank] — only the trailing token(s)
        # are ever inspected for "paid"/UPI, so a name can never be split
        # apart by an @-shaped word in the middle of it.
        import re as _re
        _UPI_PAT = _re.compile(r'^[a-zA-Z0-9.\-_]{2,}@[a-zA-Z]{2,}$')
        collector_upi = None
        if args and _UPI_PAT.match(args[-1]):
            collector_upi = args[-1]
            args = args[:-1]

        paid_ground = False
        if args and args[-1].lower() == "paid":
            paid_ground = True
            args = args[:-1]
        name = " ".join(args)
        if not name:
            raise parameterMissing("Usage: /set_collector <name> [paid] [upi@bank]")

        async with manager.get_chat_write_lock(cid):
            result = dues_svc.set_collector(
                cid, name, paid_ground,
                message.from_user.id,
                message.from_user.first_name or "Admin",
                rc_number=rc_idx,
                collector_upi=collector_upi,
            )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /pick_collector — inline selection panel ──────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/pick_collector")
async def pick_collector(message):
    """Show the active rollcall's real IN members as buttons — tap to set collector."""
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /pick_collector")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)
        rc_idx, _ = _parse_rc_suffix(args)

        rollcalls = manager.get_rollcalls(cid)
        if not rollcalls or rc_idx >= len(rollcalls):
            from exceptions import rollCallNotStarted
            raise rollCallNotStarted(
                "No active rollcall. For an already-closed game use /set_collector <name>."
            )
        rc = rollcalls[rc_idx]
        real_in = [u for u in rc.inList if isinstance(u.user_id, int) and u.user_id > 0]
        if not real_in:
            # Nobody real IN yet — jump straight to the all-members panel so a
            # non-playing collector (e.g. venue owner) can still be picked.
            await _show_member_collector_panel(cid, rc.id, rc.title)
            return

        from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
        markup = InlineKeyboardMarkup(row_width=2)
        buttons = [
            InlineKeyboardButton(u.name, callback_data=f"pickcol_{rc.id}_{u.user_id}")
            for u in real_in
        ]
        markup.add(*buttons)
        markup.row(InlineKeyboardButton(
            "👥 Someone not playing…", callback_data=f"pickcol_more_{rc.id}"))
        await bot.send_message(
            cid,
            f"📦 Who is collecting for *{_esc_md(rc.title or 'this game')}*?",
            parse_mode="Markdown", reply_markup=markup,
        )
    except Exception as e:
        await reply_error(message, e)


# Telegram caps inline keyboards at 100 buttons; well before that the panel
# becomes unusable, so show the most recently active members and point at
# /set_collector <name> for the long tail.
_MEMBER_PANEL_LIMIT = 30


def _open_rollcall(cid: int, rc_id):
    """The open rollcall with this database id, or None. The picker's buttons
    carry the id, never the number: a number moves to another game when an
    earlier rollcall ends."""
    return next((rc for rc in manager.get_rollcalls(cid) if rc.id == rc_id), None)


async def _show_member_collector_panel(cid: int, rc_id: int, rc_title: str = "",
                                       mid: int | None = None) -> None:
    """Collector picker over ALL active tracked members (not just IN voters) —
    covers the non-playing collector, e.g. a venue owner who never votes."""
    rc = _open_rollcall(cid, rc_id)
    in_ids = {u.user_id for u in rc.inList} if rc else set()
    members = [m for m in _db.get_active_members(cid) if m["user_id"] not in in_ids]
    if not members:
        raise incorrectParameter(
            "No other known members to pick from — use /set_collector <name>."
        )

    from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(*[
        InlineKeyboardButton(
            m.get("first_name") or m.get("username") or str(m["user_id"]),
            callback_data=f"pickcol_{rc_id}_{m['user_id']}",
        )
        for m in members[:_MEMBER_PANEL_LIMIT]
    ])
    overflow = ""
    if len(members) > _MEMBER_PANEL_LIMIT:
        overflow = f"\nShowing {_MEMBER_PANEL_LIMIT} — for anyone else use /set_collector <name>."
    text = (f"📦 Who is collecting for *{_esc_md(rc_title or 'this game')}*?\n"
            f"(all known members, IN or not){overflow}")
    if mid is not None:
        await safe_edit_text(cid, mid, text, parse_mode="Markdown")
        await safe_edit_markup(cid, mid, markup)
    else:
        await bot.send_message(cid, text, parse_mode="Markdown", reply_markup=markup)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("pickcol_more_"))
async def pick_collector_more_callback(call):
    """'Someone not playing…' — swap the IN-only picker for the all-members one."""
    try:
        cid = call.message.chat.id
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(
                call.id, "⛔ Only admins can set the collector", show_alert=True
            )
            return
        rc = _open_rollcall(cid, int(call.data.rsplit("_", 1)[1]))
        if rc is None:
            await bot.answer_callback_query(call.id, "That rollcall has ended.", show_alert=True)
            return
        await bot.answer_callback_query(call.id)
        await _show_member_collector_panel(cid, rc.id, rc.title, mid=call.message.message_id)
    except Exception as exc:
        logging.exception("pick_collector_more_callback failed")
        await reply_error(call.message, exc)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("pickcol_")
                            and not call.data.startswith("pickcol_more_"))
async def pick_collector_callback(call):
    try:
        cid = call.message.chat.id
        # Financial write — same admin gate as the penalty panel.
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(
                call.id, "⛔ Only admins can set the collector", show_alert=True
            )
            return

        _, rc_id_s, uid_s = call.data.split("_")
        rc_id, uid = int(rc_id_s), int(uid_s)

        async with manager.get_chat_write_lock(cid):
            rc = _open_rollcall(cid, rc_id)
            if rc is None:
                await bot.answer_callback_query(call.id, "That rollcall has ended.", show_alert=True)
                return
            target = next(
                (u for u in rc.inList if isinstance(u.user_id, int) and u.user_id == uid),
                None,
            )
            if target is not None:
                target_name = target.name
            else:
                # All-members panel pick: the collector doesn't have to be IN
                # (non-playing venue owner etc.) — as long as they're a known
                # active member.
                member = next(
                    (m for m in _db.get_active_members(cid) if m["user_id"] == uid),
                    None,
                )
                if member is None:
                    await bot.answer_callback_query(
                        call.id, "That member is unknown now — reopen /pick_collector.",
                        show_alert=True,
                    )
                    return
                target_name = (member.get("username")
                               or member.get("first_name") or str(uid))
            # By id, not by the button's text: two members with one name (or
            # the "Amit (amit_k)" that tells them apart) can't be looked up.
            result = dues_svc.set_collector(
                cid, target_name, False,
                call.from_user.id,
                call.from_user.first_name or "Admin",
                rollcall_id=rc_id, known_identity=uid,
            )

        await bot.answer_callback_query(call.id, f"📦 {target_name} is collecting")
        await safe_edit_text(cid, call.message.message_id, result["announcement"], parse_mode="Markdown")

        # UPI memory: if this member collected before with a personal UPI,
        # offer it back — one tap instead of retyping it every game. The
        # collector is already set either way; this card only decides where
        # the money routes.
        await _offer_collector_upi(cid, rc_id, uid, target_name)
    except Exception:
        logging.exception("pick_collector_callback failed")
        try:
            await bot.answer_callback_query(call.id, "Could not set collector.", show_alert=True)
        except Exception:
            pass  # already logged above; nothing more useful to do if even the alert fails


# ── Collector UPI memory ──────────────────────────────────────────────────────
# game_closures permanently stores collector_uid + collector_upi, so a
# returning collector's last UPI can be suggested instead of retyped
# (most recent closure wins → correcting it once self-heals future games).

# (cid, card_message_id) → {"rc_id", "uid", "name", "upi", "_ts"}
_pending_colupi: dict[tuple[int, int], dict] = {}
# (cid, admin_uid) → {"rc_id", "uid", "name", "_ts"} — armed by the ✏️ New UPI button
_pending_colupi_input: dict[tuple[int, int], dict] = {}


def _looks_like_vpa_reply(text: str) -> bool:
    """A reply to a "send the UPI id" prompt: one token with an @ in it.
    A sentence that merely mentions someone ("@ravi you in?") is chat, not
    an answer — capturing it would answer with an error, or worse, save it."""
    t = text.strip()
    return "@" in t and not any(c.isspace() for c in t)


async def _offer_collector_upi(cid: int, rc_id: int, uid: int, target_name: str) -> None:
    if not _money.upi_ok(cid):
        return  # UPI is INR-only; other groups pay to the group's payment details
    last_upi = _db.get_last_collector_upi(cid, uid)
    if not last_upi:
        return  # first-time collector — group UPI fallback, current behavior
    from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        InlineKeyboardButton(f"✅ Use {last_upi}"[:64], callback_data="colupi_use"),
        InlineKeyboardButton("✏️ New UPI", callback_data="colupi_new"),
        InlineKeyboardButton("🏦 Group UPI", callback_data="colupi_grp"),
    )
    sent = await bot.send_message(
        cid,
        f"💳 Route this game's fees to {_esc_md(target_name)}'s usual UPI `{_esc_md(last_upi)}`?",
        parse_mode="Markdown", reply_markup=markup,
    )
    _prune_pending(_pending_colupi)
    _pending_colupi[(cid, sent.message_id)] = {
        "rc_id": rc_id, "uid": uid, "name": target_name, "upi": last_upi,
        "_ts": datetime.now().timestamp(),
    }


@bot.callback_query_handler(func=lambda call: call.data in ("colupi_use", "colupi_new", "colupi_grp"))
async def collector_upi_callback(call):
    try:
        cid = call.message.chat.id
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(
                call.id, "⛔ Only admins can set the collector UPI", show_alert=True)
            return
        pending = _pending_colupi.pop((cid, call.message.message_id), None)
        if pending is None:
            await bot.answer_callback_query(
                call.id, "This prompt has expired — use /set_collector <name> <upi>.",
                show_alert=True)
            return

        from telebot.types import InlineKeyboardMarkup
        if call.data == "colupi_grp":
            async with manager.get_chat_write_lock(cid):
                dues_svc.set_collector(      # "" = no personal address for this game
                    cid, pending["name"], None, call.from_user.id,
                    call.from_user.first_name or "Admin",
                    rollcall_id=pending["rc_id"], known_identity=pending["uid"], collector_upi="")
            await bot.answer_callback_query(call.id, "Using the group UPI")
            await safe_edit_text(cid, call.message.message_id,
                                 "🏦 Group UPI will be used for this game.")
            await safe_edit_markup(cid, call.message.message_id, InlineKeyboardMarkup())
            return

        if call.data == "colupi_new":
            _prune_pending(_pending_colupi_input)
            _pending_colupi_input[(cid, call.from_user.id)] = {
                "rc_id": pending["rc_id"], "uid": pending["uid"], "name": pending["name"],
                "_ts": datetime.now().timestamp(),
            }
            await bot.answer_callback_query(call.id)
            await safe_edit_text(
                cid, call.message.message_id,
                f"✏️ Reply with {_esc_md(pending['name'])}'s new UPI (e.g. `name@okbank`).",
                parse_mode="Markdown")
            await safe_edit_markup(cid, call.message.message_id, InlineKeyboardMarkup())
            return

        # colupi_use — re-set the collector with the remembered UPI attached
        await bot.answer_callback_query(call.id)
        async with manager.get_chat_write_lock(cid):
            result = dues_svc.set_collector(
                cid, pending["name"], None,  # UPI only — keep the paid flag
                call.from_user.id,
                call.from_user.first_name or "Admin",
                rollcall_id=pending["rc_id"], known_identity=pending["uid"],
                collector_upi=pending["upi"],
            )
        await safe_edit_text(cid, call.message.message_id, result["announcement"],
                             parse_mode="Markdown")
        await safe_edit_markup(cid, call.message.message_id, InlineKeyboardMarkup())
    except Exception as exc:
        logging.exception("collector_upi_callback error")
        await reply_error(call.message, exc)


@bot.message_handler(func=lambda m: (
    m.from_user is not None
    and m.text is not None
    and not m.text.startswith("/")
    and _pending_live(_pending_colupi_input, (m.chat.id, m.from_user.id))
    and _looks_like_vpa_reply(m.text)
))
async def collector_upi_reply(message):
    try:
        cid = message.chat.id
        uid = message.from_user.id
        pending = _pending_colupi_input.get((cid, uid))
        if not pending:
            return
        vpa = message.text.strip()
        if not dues_svc._UPI_RE.match(vpa):
            # Keep the prompt armed so the next reply retries.
            await reply_error(message, incorrectParameter(
                "That doesn't look like a UPI id (expected name@bank) — try again."))
            return
        _pending_colupi_input.pop((cid, uid), None)
        async with manager.get_chat_write_lock(cid):
            result = dues_svc.set_collector(
                cid, pending["name"], None,  # UPI only — keep the paid flag
                uid, message.from_user.first_name or "Admin",
                rollcall_id=pending["rc_id"], known_identity=pending["uid"],
                collector_upi=vpa,
            )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /rotate_collector — round-robin auto-assignment ───────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/rotate_collector")
async def rotate_collector(message):
    """Toggle round-robin collector auto-assignment at /settle_dues."""
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /rotate_collector")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)

        if not args:
            on = bool(_db.get_or_create_chat(cid).get("collector_rotation"))
            await bot.send_message(
                cid,
                f"🔄 Collector rotation is {'ON' if on else 'OFF'}.\n"
                "Usage: /rotate_collector on · /rotate_collector off\n"
                "When on: if no collector was set before /settle_dues, the next "
                "IN member (round-robin) is assigned automatically. "
                "/set_collector or /pick_collector always override the rotation.",
            )
            return

        arg = args[0].lower()
        if arg in ("on", "true", "1", "enable"):
            async with manager.get_chat_write_lock(cid):
                result = dues_svc.set_collector_rotation(cid, enabled=True)
            await bot.send_message(cid, result["announcement"])
        elif arg in ("off", "false", "0", "disable"):
            async with manager.get_chat_write_lock(cid):
                result = dues_svc.set_collector_rotation(cid, enabled=False)
            await bot.send_message(cid, result["announcement"])
        else:
            raise incorrectParameter("Usage: /rotate_collector on · /rotate_collector off")
    except Exception as e:
        await reply_error(message, e)


# ── /mark_paid (/paid) ────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/mark_paid")
@bot.message_handler(func=lambda m: _cmd(m.text) == "/paid")
async def mark_paid(message):
    try:
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)
        if not args:
            # No args: admin-only panel listing everyone with an outstanding
            # balance. /mark_paid <name> [amount] below is unchanged — still
            # works for admins AND the designated collector, from a script or
            # muscle memory.
            if (await admin_rights(message, manager) is False
                    and not _db.has_ever_been_collector(cid, message.from_user.id)):
                raise insufficientPermissions(
                    "Only admins or a collector can mark payments."
                )
            from handlers.payment_panel import send_payment_panel
            await send_payment_panel(cid)
            return

        amount = None
        to_fund = extra = False
        while len(args) >= 2 and args[-1].lower() in ("fund", "extra"):
            if args.pop().lower() == "fund":
                to_fund = True
            else:
                extra = True
        if len(args) >= 2 and _money.looks_like_amount(args[-1]):
            amount = _money.parse(cid, args[-1])
            args = args[:-1]
        name = " ".join(args)

        is_admin = await admin_rights(message, manager) is not False

        async with manager.get_chat_write_lock(cid):
            result = dues_svc.mark_paid(
                cid, name,
                actor_uid=message.from_user.id,
                actor_name=message.from_user.first_name or "someone",
                amount=amount,
                is_admin=is_admin,
                **({"receiver": "fund"} if to_fund else {}),
                **({"allow_extra": True} if extra else {}),
            )
        from handlers.payment_panel import post_payment
        if await post_payment(cid, result):
            # Added to a message further up: a 👍 on the command says it worked.
            try:
                from telebot.types import ReactionTypeEmoji
                await bot.set_message_reaction(cid, message.message_id, [ReactionTypeEmoji("👍")])
            except Exception:
                await bot.send_message(cid, "✅ Recorded.", disable_notification=True)
    except duesTooMuch as e:
        # The way to record it anyway, for money really given in advance.
        await bot.send_message(message.chat.id, f"⚠️ {e}\nPaid in advance? /mark_paid {e.name} "
                                                f"{_money.number(message.chat.id, e.amount)} extra")
    except Exception as e:
        await reply_error(message, e)


# ── /reimburse ────────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/reimburse")
async def reimburse(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /reimburse")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)
        if len(args) < 2:
            raise parameterMissing("Usage: /reimburse <name> <amount> [reason]")
        # Same multi-word-name handling as /waive — scan for the amount
        # token instead of assuming the name is always exactly args[0].
        amount_idx = next(
            (i for i, tok in enumerate(args) if i > 0 and _money.looks_like_amount(tok)),
            None,
        )
        if amount_idx is None:
            raise incorrectParameter("Add the amount after the name. Example: /reimburse Alice 200 balls")
        name = " ".join(args[:amount_idx])
        amount = _money.parse(cid, args[amount_idx])
        reason = " ".join(args[amount_idx + 1:])

        async with manager.get_chat_write_lock(cid):
            result = dues_svc.reimburse(
                cid, name, amount, reason,
                message.from_user.id,
                message.from_user.first_name or "Admin",
            )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /add_adhoc ────────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/add_adhoc")
async def add_adhoc(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /add_adhoc")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)
        if not args:
            raise parameterMissing("Usage: /add_adhoc <name>")
        name = " ".join(args)

        async with manager.get_chat_write_lock(cid):
            result = dues_svc.add_adhoc(
                cid, name,
                message.from_user.id,
                message.from_user.first_name or "Admin",
            )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /cancel_game_dues ─────────────────────────────────────────────────────────
# Two-step: the command resolves WHICH game (by position) and shows a card;
# the button carries that game's rollcall_id, never a position. Cancelling
# deletes the closure, which shifts every position by one — so a duplicated
# one-step command used to reverse a second, different game. Now a repeated
# tap (or a second card for the same game) finds the closure gone and stops.

@bot.message_handler(func=lambda m: _cmd(m.text) == "/cancel_game_dues")
async def cancel_game_dues(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /cancel_game_dues")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)
        # ::N suffix — 0-based index into closures ordered newest-first.
        # No suffix (or ::1) → latest; ::2 → second most recent.
        n_idx, _ = _parse_rc_suffix(args)

        closure = _db.get_nth_game_closure(cid, n_idx)
        if closure is None:
            raise duesNothingToClose(
                "No closed game found to cancel."
                + (" Use /cancel_game_dues ::2 for an older game." if n_idx == 0 else "")
            )
        rc_id = closure["rollcall_id"]
        dues_svc.require_cancellable(cid, rc_id)  # e.g. pre-season game → refuse now
        text = (
            f"🔁 *Cancel dues for {_esc_md(closure['title'])}?*\n"
            f"{closure['in_count']} player{'s' if closure['in_count'] != 1 else ''} "
            f"× {_money.fmt(cid, closure['per_head'])} (ground {_money.fmt(cid, closure['ground_cost'])})\n\n"
            "Every charge from this game is reversed (payments stay as credits) "
            "and it goes back to /settle\\_dues to be re-closed."   # escaped: a bare _ is unbalanced Markdown — Telegram refused the whole card
        )
        from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
        markup = InlineKeyboardMarkup(row_width=2)
        markup.row(
            InlineKeyboardButton("🔁 Cancel its dues", callback_data=f"cgd_go:{rc_id}"),
            InlineKeyboardButton("❌ Keep", callback_data="cgd_keep"),
        )
        await bot.send_message(cid, text, parse_mode="Markdown", reply_markup=markup)
    except Exception as e:
        await reply_error(message, e)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("cgd_go:"))
async def cancel_game_dues_confirm_callback(call):
    try:
        cid = call.message.chat.id
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(
                call.id, "⛔ Only admins can cancel game dues", show_alert=True)
            return
        rc_id = int(call.data.split(":", 1)[1])
        in_hub = (cid, call.message.message_id) in _hub._views      # from /dues, not /cancel_game_dues
        if not in_hub:      # that one is redrawn below
            from telebot.types import InlineKeyboardMarkup
            await safe_edit_markup(cid, call.message.message_id, InlineKeyboardMarkup())

        async with manager.get_chat_write_lock(cid):
            # Re-check inside the lock: a second tap / second card for the same
            # game must find it already cancelled, not reverse something else.
            if _db.get_game_closure(rc_id) is None:
                await bot.answer_callback_query(
                    call.id, "Already cancelled — nothing changed.", show_alert=True)
                return
            result = dues_svc.cancel_game_credit(
                cid, rc_id,
                call.from_user.id,
                call.from_user.first_name or call.from_user.username or "Admin",
            )
        await bot.answer_callback_query(call.id, "Cancelled")
        # Money post — always sends, shh or not (ledger durability rule).
        await _post_saved(cid, result["announcement"])
        if in_hub:
            await _hub.show(cid, call.message.message_id, "home")
    except Exception as exc:
        logging.exception("cancel_game_dues_confirm_callback error")
        await reply_error(call.message, exc)


@bot.callback_query_handler(func=lambda call: call.data == "cgd_keep")
async def cancel_game_dues_keep_callback(call):
    try:
        cid = call.message.chat.id
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(
                call.id, "⛔ Only admins can cancel game dues", show_alert=True)
            return
        await bot.answer_callback_query(call.id, "Kept")
        await safe_edit_text(cid, call.message.message_id, "✅ Kept — game dues unchanged.")
        from telebot.types import InlineKeyboardMarkup
        await safe_edit_markup(cid, call.message.message_id, InlineKeyboardMarkup())
    except Exception as exc:
        logging.exception("cancel_game_dues_keep_callback error")
        await reply_error(call.message, exc)


# ── /my_dues (/md) — user-scoped ─────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/my_dues")
@bot.message_handler(func=lambda m: _cmd(m.text) == "/md")
async def my_dues(message):
    try:
        cid = message.chat.id
        if message.chat.type == "private":        # with the bot alone: every group, game by game
            from handlers.my_dues import open_private
            await open_private(message)
            return
        _require_dues_enabled(cid)
        uid = message.from_user.id
        result = dues_svc.my_dues(cid, uid)
        balance = result["balance"]
        entries = result["entries"]

        if balance == 0 and not entries:
            await bot.send_message(cid, "✅ You have no outstanding dues.")
            return

        if balance > 0:
            lines = [f"💰 *Your dues:* {_money.fmt(cid, balance)}"]
        elif balance < 0:
            lines = [f"💳 *Your balance:* {_money.fmt(cid, -balance)} credit"]
        else:
            lines = ["✅ *All settled* — you owe nothing."]
        if entries:
            lines.append("\n*Recent entries:*")
            for e in entries[:5]:
                sign = "+" if e["amount"] > 0 else ""
                lines.append(f"  {sign}{_money.fmt(cid, e['amount'])} {_esc_md(dues_svc.entry_text(e, cid))}")

        if balance > 0:
            lines.append("")
            for p in dues_svc.payees(cid, uid):
                what = ", ".join(_esc_md(x["label"]) for x in p["parts"])
                who = f" ({_esc_md(p['receiver_name'])})" if p["receiver_name"] else ""
                if not p["upi"]:
                    if p["receiver_name"]:
                        lines.append(f"💵 Pay {_money.fmt(cid, p['amount'])} to {_esc_md(p['receiver_name'])} — {what}")
                else:
                    lines.append(f"💳 Pay {_money.fmt(cid, p['amount'])} → `{p['upi']}`{who} — {what}")

        await send_md_fallback(cid, "\n".join(lines))
    except Exception as e:
        await reply_error(message, e)


# ── /dues — admin full ledger ─────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/dues")
async def dues(message):
    """/dues — everything about dues in one message (handlers/dues_hub)."""
    try:
        if message.chat.type == "private":
            from handlers.my_dues import open_private
            await open_private(message)
            return
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /dues — use /my_dues for your own balance.")
        cid = message.chat.id
        _require_dues_enabled(cid)
        await _hub.show(cid, None, "home")
    except Exception as e:
        await reply_error(message, e)


# ── /fund ─────────────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/fund")
async def fund(message):
    try:
        cid = message.chat.id
        _require_dues_enabled(cid)
        result = dues_svc.fund_summary(cid)
        bal = result["fund_balance"]
        await bot.send_message(
            cid,
            f"🏦 *{dues_svc.FUND}:* {_money.fmt(cid, bal)}\n"
            "_(Balance = booked amounts; not necessarily cash in hand.)_",
            parse_mode="Markdown",
        )
    except Exception as e:
        await reply_error(message, e)


# ── /fund_history (/fh) ───────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/fund_history")
@bot.message_handler(func=lambda m: _cmd(m.text) == "/fh")
async def fund_history(message):
    try:
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)
        if args and args[0].lower() == "month":
            start, end, label = dues_svc.last_month(cid)
            said = dues_svc.fund_statement_text(cid, start, end, label)
            await bot.send_message(cid, said or f"🏦 Nothing went in or out of {dues_svc.FUND} in {label}.")
            return
        page = 1
        if args:
            try:
                page = min(max(1, int(args[0])), 10_000)
            except ValueError:
                pass
        per_page = 10
        offset = (page - 1) * per_page
        result = dues_svc.fund_history(cid, limit=per_page, offset=offset)
        txns = result["transactions"]
        total = result["total"]
        total_pages = max(1, (total + per_page - 1) // per_page)

        if not txns:
            await bot.send_message(cid, "🏦 No fund transactions yet.")
            return

        lines = [f"🏦 *Fund history* (page {page}/{total_pages}):"]
        for t in txns:
            sign = "+" if t["amount"] > 0 else ""
            ts = str(t.get("created_at", ""))[:10]
            desc = _esc_md(t.get("description", ""))
            lines.append(f"  {sign}{_money.fmt(cid, t['amount'])} {_esc_md(t['txn_type'])} — {desc} [{ts}]")

        await send_md_fallback(cid, "\n".join(lines))
    except Exception as e:
        await reply_error(message, e)


# ── /log_expense (/le) ────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/log_expense")
@bot.message_handler(func=lambda m: _cmd(m.text) == "/le")
async def log_expense(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /log_expense")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)
        if len(args) < 2:
            raise parameterMissing("Usage: /log_expense <amount> <description>")
        amount = _money.parse(cid, args[0])
        description = " ".join(args[1:])

        result = dues_svc.log_expense(
            cid, amount, description,
            message.from_user.id,
            message.from_user.first_name or "Admin",
        )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /fund_topup ───────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/fund_topup")
async def fund_topup(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /fund_topup")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)
        if not args:
            raise parameterMissing("Usage: /fund_topup <amount> [description]")
        amount = _money.parse(cid, args[0])
        description = " ".join(args[1:]) if len(args) > 1 else "manual top-up"

        result = dues_svc.fund_topup(
            cid, amount, description,
            message.from_user.id,
            message.from_user.first_name or "Admin",
        )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /remind_dues ──────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/remind_dues")
async def remind_dues(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /remind_dues")
        cid = message.chat.id
        _require_dues_enabled(cid)
        r = await send_dues_reminder(cid)
        if not r["sent"]:
            await bot.send_message(cid, "✅ Everyone is settled up!" if not r["owed"]
                                   else f"🔕 {reminded_text(r['hours_ago'])}")
    except Exception as e:
        await reply_error(message, e)


# ── /set_upi ──────────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/set_upi")
async def set_upi(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /set_upi")
        cid = message.chat.id
        args = _parse_args(message.text)
        if not args:
            raise parameterMissing("Usage: /set_upi <vpa@bank>  e.g. /set_upi amit@upi")
        vpa = args[0]
        result = dues_svc.set_upi(
            cid, vpa,
            message.from_user.id,
            message.from_user.first_name or "Admin",
            settled_too=len(args) > 1 and args[1].lower() == "all",
        )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /set_treasury_upi ─────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/set_treasury_upi")
async def set_treasury_upi(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /set_treasury_upi")
        cid = message.chat.id
        args = _parse_args(message.text)
        if not args:
            raise parameterMissing(
                "Usage: /set_treasury_upi <vpa@bank>  e.g. /set_treasury_upi treasurer@upi"
            )
        vpa = args[0]
        result = dues_svc.set_treasury_upi(
            cid, vpa,
            message.from_user.id,
            message.from_user.first_name or "Admin",
        )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /penalties ───────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/penalties")
async def penalties(message):
    try:
        # No dues-enabled guard: /penalties is a setup-info command so admins can
        # review tiers before or after enabling dues, consistent with /add_penalty
        # and /remove_penalty which also bypass the guard.
        result = dues_svc.list_penalty_tiers(message.chat.id)
        await send_md_fallback(message.chat.id, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /add_penalty ──────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/add_penalty")
async def add_penalty(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /add_penalty")
        cid = message.chat.id
        args = _parse_args(message.text)
        if len(args) < 2:
            raise parameterMissing(
                "Usage: /add_penalty <name> <amount> [mins:<N>] [ditch] [description]\n"
                "  mins:<N>  — auto-select this tier when ≥N minutes late (/mark_late)\n"
                "  ditch     — mark as the no-show tier (/mark_ditch)\n"
                "Examples:\n"
                "  /add_penalty slightly_late 50 mins:1 under 15 min late\n"
                "  /add_penalty very_late 100 mins:20 significantly late\n"
                "  /add_penalty no_show 200 ditch missed the game"
            )
        amount = _money.parse(cid, args[1], what="Penalty amount")

        name = args[0]
        mins_threshold = None
        is_ditch_flag = False
        desc_parts = []
        for part in args[2:]:
            low = part.lower()
            if low.startswith("mins:"):
                try:
                    mins_threshold = int(low[5:])
                except ValueError:
                    raise incorrectParameter("mins: must be followed by a whole number. Example: mins:15")
            elif low == "ditch":
                is_ditch_flag = True
            else:
                desc_parts.append(part)

        result = dues_svc.add_penalty_tier(
            cid, name, amount, " ".join(desc_parts),
            message.from_user.id,
            message.from_user.first_name or "Admin",
            late_minutes_threshold=mins_threshold,
            is_ditch=is_ditch_flag,
        )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /mark_late ────────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/mark_late")
@bot.message_handler(func=lambda m: _cmd(m.text) == "/ml")
async def mark_late(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /mark_late")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)
        if len(args) < 2:
            raise parameterMissing(
                "Usage: /mark_late <player_name> <minutes>\n"
                "Example: /mark_late Alice 20\n"
                "The correct tier is chosen automatically from configured thresholds."
            )
        try:
            minutes = int(args[-1])
        except ValueError:
            raise incorrectParameter(
                "Last argument must be the number of minutes late.\n"
                "Example: /mark_late Alice 20"
            )
        player_name = " ".join(args[:-1])
        async with manager.get_chat_write_lock(cid):
            result = dues_svc.mark_late(
                cid, player_name, minutes,
                message.from_user.id,
                message.from_user.first_name or "Admin",
            )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /mark_ditch ───────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/mark_ditch")
@bot.message_handler(func=lambda m: _cmd(m.text) == "/mdt")
async def mark_ditch(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /mark_ditch")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)
        if not args:
            raise parameterMissing(
                "Usage: /mark_ditch <player_name>\n"
                "Example: /mark_ditch Bob"
            )
        player_name = " ".join(args)
        async with manager.get_chat_write_lock(cid):
            result = dues_svc.mark_ditch(
                cid, player_name,
                message.from_user.id,
                message.from_user.first_name or "Admin",
            )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /remove_penalty ───────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/remove_penalty")
async def remove_penalty(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /remove_penalty")
        cid = message.chat.id
        args = _parse_args(message.text)
        if not args:
            raise parameterMissing("Usage: /remove_penalty <tier_name>")
        name = args[0]
        result = dues_svc.remove_penalty_tier(
            cid, name,
            message.from_user.id,
            message.from_user.first_name or "Admin",
        )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /set_round_step ───────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/set_round_step")
async def set_round_step(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /set_round_step")
        cid = message.chat.id
        args = _parse_args(message.text)
        if not args:
            raise parameterMissing("Usage: /set_round_step <step>  e.g. /set_round_step 5")
        step = (1 if args[0].lower() in ("exact", "off", "none", "0") and _money.in_paise(cid)
                else _money.parse(cid, args[0], what="Step"))
        if step <= 0:
            raise incorrectParameter("Step must be more than zero.")
        result = dues_svc.set_round_step(
            cid, step,
            message.from_user.id,
            message.from_user.first_name or "Admin",
        )
        await _post_saved(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /currency ──────────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/currency")
async def currency_cmd(message):
    """Show the group's currency; admins set it while no money is on record."""
    try:
        cid = message.chat.id
        args = _parse_args(message.text)
        if not args:
            m = _money.meta(cid)
            await bot.send_message(
                cid,
                f"💱 This group's currency: {m['code']} ({m['symbol'].strip()})"
                + (f", amounts with {m['decimals']} decimals" if m["decimals"] else ", whole amounts")
                + ".\nAdmins can change it before any money is recorded: /currency USD\n"
                f"Codes: {', '.join(sorted(_money.CURRENCIES))}")
            return
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /currency <code>")
        result = dues_svc.set_currency(cid, args[0], message.from_user.id,
                                       message.from_user.first_name or "Admin")
        await bot.send_message(cid, result["announcement"])
    except Exception as e:
        await reply_error(message, e)


# ── /enable_dues / /disable_dues ─────────────────────────────────────────────

# Guided setup after /enable_dues: a live status card instead of a plain-text
# command dump — the critical miss it prevents is a group with no UPI set,
# which would leave every /settle_dues close without a payment address/QR.

_pending_upi_input: dict[tuple[int, int], dict] = {}


def _dues_setup_card(cid: int):
    """(text, markup) for the setup-status card. Re-rendered by the Re-check
    button so the admin can watch items turn green as they configure."""
    s = dues_svc.get_dues_settings(cid)
    tiers = _db.get_penalty_tiers(cid)
    upi, t_upi = s["upi_vpa"], s["treasury_upi"]

    lines = ["💰 *Dues & Treasury — setup*", ""]
    lines.append(f"✅ Group UPI: `{_esc_md(upi)}`" if upi
                 else "⚠️ Group UPI: *not set* — payment QRs need this")
    lines.append(f"✅ Treasury UPI: `{_esc_md(t_upi)}`" if t_upi
                 else "◻ Treasury UPI: optional (penalties/fund) — falls back to group UPI")
    lines.append(f"✅ Penalty tiers: {len(tiers)} defined (see `/penalties`)" if tiers
                 else "⚠️ Penalty tiers: none — `/add_penalty <name> <amount>`")
    lines.append(f"✅ Rounding: {dues_svc.round_text(cid, s['dues_round_step'])} (`/set_round_step`)")
    lines.append("")
    if upi:
        lines.append("All set — `/src` starts a game, `/settle_dues` closes the books after.")
    else:
        lines.append("Tap the button below and reply with your UPI to finish setup.")

    from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
    markup = InlineKeyboardMarkup(row_width=2)
    buttons = []
    if not upi:
        buttons.append(InlineKeyboardButton("💳 Set UPI now", callback_data="dues_setup_upi"))
    buttons.append(InlineKeyboardButton("🔄 Re-check", callback_data="dues_setup_check"))
    markup.add(*buttons)
    return "\n".join(lines), markup


@bot.message_handler(func=lambda m: _cmd(m.text) == "/enable_dues")
async def enable_dues(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /enable_dues")
        cid = message.chat.id
        dues_svc.enable(cid)
        await bot.send_message(
            cid,
            "✅ *Dues & Treasury enabled* for this group.\n\n"
            "Default penalty tiers seeded (edit with `/add_penalty` / `/remove_penalty`):\n"
            f"• *late\\_short* {_money.fmt(cid, _money.typical(cid, 50))} — under 15 min late\n"
            f"• *late\\_long* {_money.fmt(cid, _money.typical(cid, 100))} — 15+ min late\n"
            f"• *ditch* {_money.fmt(cid, _money.typical(cid, 200))} — no-show / absent",
            parse_mode="Markdown",
        )
        text, markup = _dues_setup_card(cid)
        await bot.send_message(cid, text, parse_mode="Markdown", reply_markup=markup)
    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda m: _cmd(m.text) == "/dues_setup")
async def dues_setup(message):
    """Re-open the setup-status card anytime (also linked from /enable_dues)."""
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /dues_setup")
        cid = message.chat.id
        _require_dues_enabled(cid)
        text, markup = _dues_setup_card(cid)
        await bot.send_message(cid, text, parse_mode="Markdown", reply_markup=markup)
    except Exception as e:
        await reply_error(message, e)


@bot.callback_query_handler(func=lambda call: call.data == "dues_setup_check")
async def dues_setup_check_callback(call):
    try:
        cid = call.message.chat.id
        await bot.answer_callback_query(call.id)
        text, markup = _dues_setup_card(cid)
        await safe_edit_text(cid, call.message.message_id, text, parse_mode="Markdown")
        await safe_edit_markup(cid, call.message.message_id, markup)
    except Exception as exc:
        logging.exception("dues_setup_check_callback error")
        await reply_error(call.message, exc)


@bot.callback_query_handler(func=lambda call: call.data == "dues_setup_upi")
async def dues_setup_upi_callback(call):
    try:
        cid = call.message.chat.id
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(
                call.id, "⛔ Only admins can set the UPI", show_alert=True
            )
            return
        _prune_pending(_pending_upi_input)
        _pending_upi_input[(cid, call.from_user.id)] = {
            "card_mid": call.message.message_id,
            "_ts": datetime.now().timestamp(),
        }
        await bot.answer_callback_query(call.id)
        await bot.send_message(
            cid, "✏️ Reply with the group UPI id (e.g. `name@okbank`).",
            parse_mode="Markdown",
        )
    except Exception as exc:
        logging.exception("dues_setup_upi_callback error")
        await reply_error(call.message, exc)


@bot.message_handler(func=lambda m: (
    m.from_user is not None
    and m.text is not None
    and not m.text.startswith("/")
    and _pending_live(_pending_upi_input, (m.chat.id, m.from_user.id))
    and _looks_like_vpa_reply(m.text)
))
async def dues_setup_upi_reply(message):
    try:
        cid = message.chat.id
        uid = message.from_user.id
        pending = _pending_upi_input.get((cid, uid))
        if not pending:
            return
        vpa, name = message.text.strip(), message.from_user.first_name or message.from_user.username or "Admin"
        which = pending.get("which")
        try:
            if which == "collector":
                vpa = dues_svc._payment_handle(cid, vpa, "ravi@okbank")
                async with manager.get_chat_write_lock(cid):
                    row = _db.get_rollcall_in_chat(pending["rollcall_id"], cid) or {}
                    # Someone else collects now: this address isn't theirs.
                    if row.get("collector_uid") == pending["uid"]:
                        dues_svc.set_collector(cid, "", None, uid, name, collector_upi=vpa,
                                               rollcall_id=pending["rollcall_id"], known_identity=pending["uid"])
            else:
                result = (dues_svc.set_treasury_upi if which == "fund" else dues_svc.set_upi)(cid, vpa, uid, name)
        except incorrectParameter as bad:
            # Invalid VPA — keep the pending slot so the next reply retries.
            await reply_error(message, bad)
            return
        _pending_upi_input.pop((cid, uid), None)
        if which == "collector":
            await _hub.show(cid, pending["mid"], "card", pending["rollcall_id"])
            return
        await _post_saved(cid, result["announcement"])
        if which:
            await _hub.show(cid, pending["mid"], "settings")
            return
        # Refresh the setup card so the UPI line flips to green in place.
        text, markup = _dues_setup_card(cid)
        await safe_edit_text(cid, pending["card_mid"], text, parse_mode="Markdown")
        await safe_edit_markup(cid, pending["card_mid"], markup)
    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda m: _cmd(m.text) == "/dues_nudges")
async def dues_nudges(message):
    """Toggle the automatic weekly dues reminder (one group post on Sunday evening)."""
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /dues_nudges")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)

        if not args:
            current = bool(_db.get_or_create_chat(cid).get("dues_weekly_nudge"))
            await bot.send_message(
                cid,
                f"🗓 Weekly dues reminder is {'ON, Sundays from 6 pm' if current else 'OFF'}.\n"
                "Usage: /dues_nudges on · /dues_nudges off\n"
                "When on: one post on Sunday evening tags everyone who owes, with what "
                "and where to pay. Nothing is sent when everyone is settled.",
            )
            return

        arg = args[0].lower()
        if arg in ("on", "true", "1", "enable"):
            dues_svc.set_weekly(cid, "nudge", True, message.from_user.id,
                                message.from_user.first_name or "Admin")
            await bot.send_message(
                cid,
                "🗓 Weekly dues reminder ON: one post on Sunday evening tags everyone "
                "who owes. Nothing is sent when everyone is settled.",
            )
        elif arg in ("off", "false", "0", "disable"):
            dues_svc.set_weekly(cid, "nudge", False, message.from_user.id,
                                message.from_user.first_name or "Admin")
            await bot.send_message(cid, "🗓 Weekly dues reminder OFF.")
        else:
            raise incorrectParameter("Usage: /dues_nudges on · /dues_nudges off")
    except Exception as e:
        await reply_error(message, e)


# ── /new_season — self-serve season reset ─────────────────────────────────────
# Zeroes balances with compensating entries (never deletes) and stamps a fresh
# dues epoch. The confirm card is the only way to execute it, and the fund
# choice (carry vs zero) is made there explicitly — no default to get wrong.

@bot.message_handler(func=lambda m: _cmd(m.text) in ("/new_season", "/dues_reset"))
async def new_season_cmd(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /new_season")
        cid = message.chat.id
        _require_dues_enabled(cid)

        preview = dues_svc.new_season_preview(cid)
        if not preview["members"] and preview["fund_balance"] == 0:
            await bot.send_message(
                cid, f"Nothing to reset — all balances and the fund are already at {_money.fmt(cid, 0)}.")
            return

        lines = [
            "🏁 *Close the season?*",
            "",
            f"This will clear {preview['members']} balance{'s' if preview['members'] != 1 else ''}:",
        ]
        if preview["owed_total"]:
            lines.append(f"• {_money.fmt(cid, preview['owed_total'])} still owed — will be *forgiven, not collected*")
        if preview["credit_total"]:
            lines.append(f"• {_money.fmt(cid, preview['credit_total'])} in member credits — will be cleared")
        lines += [
            f"• {dues_svc.FUND}: {_money.fmt(cid, preview['fund_balance'])}",
            "",
            "History is kept (nothing is deleted) and every clearing posts to "
            "this chat. Choose what happens to the fund:",
        ]
        from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
        markup = InlineKeyboardMarkup(row_width=2)
        markup.row(
            InlineKeyboardButton("🏦 Carry fund forward", callback_data="season_go:carry"),
            InlineKeyboardButton("🧹 Zero everything", callback_data="season_go:zero"),
        )
        markup.row(InlineKeyboardButton("❌ Cancel", callback_data="season_cancel"))
        await bot.send_message(cid, "\n".join(lines), parse_mode="Markdown", reply_markup=markup)
    except Exception as e:
        await reply_error(message, e)


@bot.callback_query_handler(func=lambda call: call.data in ("season_go:carry", "season_go:zero"))
async def new_season_confirm_callback(call):
    try:
        cid = call.message.chat.id
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(
                call.id, "⛔ Only admins can close the season", show_alert=True)
            return
        zero_fund = call.data.endswith(":zero")
        await bot.answer_callback_query(call.id, "Closing the season…")
        from telebot.types import InlineKeyboardMarkup
        await safe_edit_markup(cid, call.message.message_id, InlineKeyboardMarkup())

        async with manager.get_chat_write_lock(cid):
            result = dues_svc.new_season(
                cid, zero_fund,
                call.from_user.id,
                call.from_user.first_name or call.from_user.username or "Admin",
            )
        # Money post — always sends, shh or not (ledger durability rule).
        await _post_saved(cid, result["announcement"])
    except Exception as exc:
        logging.exception("new_season_confirm_callback error")
        await reply_error(call.message, exc)


@bot.callback_query_handler(func=lambda call: call.data == "season_cancel")
async def new_season_cancel_callback(call):
    try:
        cid = call.message.chat.id
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(
                call.id, "⛔ Only admins can close the season", show_alert=True)
            return
        await bot.answer_callback_query(call.id, "Cancelled")
        await safe_edit_text(cid, call.message.message_id,
                             "❌ Season reset cancelled — nothing changed.")
        from telebot.types import InlineKeyboardMarkup
        await safe_edit_markup(cid, call.message.message_id, InlineKeyboardMarkup())
    except Exception as exc:
        logging.exception("new_season_cancel_callback error")
        await reply_error(call.message, exc)


@bot.message_handler(func=lambda m: _cmd(m.text) == "/disable_dues")
async def disable_dues(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /disable_dues")
        cid = message.chat.id
        _db.update_chat_settings(cid, dues_enabled=0)
        await bot.send_message(
            cid,
            "⛔ *Dues & Treasury disabled* for this group.\n"
            "Existing ledger data is preserved. Re-enable with `/enable_dues`.",
            parse_mode="Markdown",
        )
    except Exception as e:
        await reply_error(message, e)


# ── /dues_snapshot — post current state to group ─────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/dues_snapshot")
@bot.message_handler(func=lambda m: _cmd(m.text) == "/ds")
async def dues_snapshot(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /dues_snapshot")
        cid = message.chat.id
        _require_dues_enabled(cid)
        result = dues_svc.dues_snapshot(cid)
        await send_md_fallback(cid, result["text"])
    except Exception as e:
        await reply_error(message, e)


# ── /dues_export — send CSV file to chat ─────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/dues_export")
@bot.message_handler(func=lambda m: _cmd(m.text) == "/de")
async def dues_export(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /dues_export")
        cid = message.chat.id
        _require_dues_enabled(cid)
        import io, datetime as _dt
        csv_str = dues_svc.dues_export_csv(cid)
        data_rows = [l for l in csv_str.splitlines() if l.strip()][1:]  # skip header
        if not data_rows:
            await bot.send_message(cid, "No dues data yet.")
            return
        date_str = _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%d")
        filename = f"dues_export_{date_str}.csv"
        buf = io.BytesIO(csv_str.encode("utf-8"))
        buf.name = filename
        await bot.send_document(
            cid, buf,
            caption=f"📊 Dues export — {date_str}",
            visible_file_name=filename,
        )
    except Exception as e:
        await reply_error(message, e)


# ── /dues_record — the file the dues can be rebuilt from ─────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/dues_record")
async def dues_record(message):
    """/dues_record — post the group's record file now;
    on|off — keep one in this chat; email|email off — send it to me weekly."""
    try:
        from services import dues_record as record
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /dues_record")
        cid, who = message.chat.id, message.from_user
        _require_dues_enabled(cid)
        sub = " ".join(_parse_args(message.text)).lower()
        if sub in ("email", "email off"):
            record.set_mail(cid, who.id, sub == "email")
            await bot.send_message(cid, "📧 You'll get the dues record by email on Sunday evenings, when money moved."
                                   if sub == "email" else "📧 No more dues record emails for you.")
            return
        if sub not in ("", "on", "off"):
            raise incorrectParameter("Use /dues_record, or add on, off, email or email off.")
        if sub:
            record.set_on(cid, sub == "on", who.id, who.first_name or "Admin")
        if not record.is_on(cid):
            await bot.send_message(cid, "📒 The dues record isn't kept in this chat (it still goes to the server's "
                                        "backup folder). Switch it on with /dues_record on.")
        elif not any(_db.money_counts().get(cid, (0, 0))):
            await bot.send_message(cid, "📒 No dues recorded yet. The record file starts with the first one.")
        else:
            await record.post(cid, disable_notification=True)
    except Exception as e:
        await reply_error(message, e)


# ── /card — match-day card ────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/card")
@bot.message_handler(func=lambda m: _cmd(m.text) == "/mc")
async def matchday_card(message):
    """Send a shareable match-day card image showing the current IN list."""
    try:
        from functions import roll_call_not_started
        cid = message.chat.id
        if not roll_call_not_started(message, manager):
            from exceptions import rollCallNotStarted
            raise rollCallNotStarted("No active rollcall. Start one with /src first.")

        args     = _parse_args(message.text)
        rc_idx, _ = _parse_rc_suffix(args)
        rc       = manager.get_rollcall(cid, rc_idx)
        if rc is None:
            from exceptions import rollCallNotStarted
            raise rollCallNotStarted("Rollcall not found.")

        in_names = [u.name for u in rc.inList]
        if not in_names:
            await bot.send_message(cid, "Nobody is IN yet — card will be more useful once people vote.")
            return

        from utils.card_gen import matchday_card as _gen_card
        # The day of the game; with no time set, today where the group is.
        from services.templates import _chat_tz
        date_str = (rc.finalizeDate or datetime.now(_chat_tz(cid))).strftime("%A, %-d %b %Y")
        buf      = _gen_card(rc.title or "Game Day", date_str, in_names)
        caption  = f"📋 *{_esc_md(rc.title or 'Game Day')}* — {len(in_names)} players IN"
        await bot.send_photo(cid, buf, caption=caption, parse_mode="Markdown")
    except Exception as e:
        await reply_error(message, e)


# ── /dues_report ─────────────────────────────────────────────────────────────

@bot.message_handler(func=lambda m: _cmd(m.text) == "/dues_report")
@bot.message_handler(func=lambda m: _cmd(m.text) == "/dr")
async def dues_report(message):
    """Toggle or query the weekly auto-posted dues snapshot (Sunday >= 20:00)."""
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /dues_report")
        cid  = message.chat.id
        args = _parse_args(message.text)
        if not args:
            chat = _db.get_or_create_chat(cid)
            status = "on" if chat.get("dues_report_enabled") else "off"
            await bot.send_message(
                cid,
                f"📋 Weekly dues report is currently *{status}*.\n"
                f"Use /dues\\_report weekly to enable or /dues\\_report off to disable.",
                parse_mode="Markdown",
            )
            return
        sub = args[0].lower()
        if sub in ("weekly", "on"):
            dues_svc.set_weekly(cid, "report", True, message.from_user.id,
                                message.from_user.first_name or "Admin")
            await bot.send_message(
                cid,
                "✅ Weekly dues report *enabled*. A snapshot will be posted every "
                "Sunday evening (≥ 20:00 local time).",
                parse_mode="Markdown",
            )
        elif sub == "off":
            dues_svc.set_weekly(cid, "report", False, message.from_user.id,
                                message.from_user.first_name or "Admin")
            await bot.send_message(cid, "🔕 Weekly dues report *disabled*.", parse_mode="Markdown")
        else:
            await bot.send_message(
                cid,
                "Usage: /dues\\_report weekly  — enable\n"
                "       /dues\\_report off     — disable\n"
                "       /dues\\_report         — show current status",
                parse_mode="Markdown",
            )
    except Exception as e:
        await reply_error(message, e)


# ── Background helpers ────────────────────────────────────────────────────────

async def _send_close_qr(cid: int, upi: str, per_head: int | None, game: str = "") -> None:
    """Send QR code + VPA text for the per-head amount after /settle_dues;
    per_head None is the fines' address, the payer types the amount.
    UPI groups (INR) only — a UPI QR carries cu=INR; other groups already
    have "Pay X to: <details>" in the close post."""
    if not _money.upi_ok(cid):
        return
    try:
        from utils.card_gen import qr_png
        buf     = qr_png(upi, _money.number(cid, per_head) if per_head else None)
        caption = (f"💳 Pay *{_money.fmt(cid, per_head)}* to: `{upi}`\n_Scan QR or copy the VPA above._" if per_head else
                   f"🏦 {dues_svc.FUND} (fines): `{upi}`\n_Scan and type your amount. “What I owe” shows it._")
        if game:        # several games' QR codes can be in the chat, each for its own address
            caption = f"🏟 {_esc_md(game)}\n{caption}"
        await bot.send_photo(cid, buf, caption=caption, parse_mode="Markdown", disable_notification=True)
    except Exception:
        logging.exception("_send_close_qr failed")


async def _send_close_receipt(cid: int, result: dict) -> None:
    """Send a receipt card image summarising the just-closed game."""
    try:
        from utils.card_gen import close_receipt_card
        balances = _db.get_all_dues_balances(cid, nonzero_only=False)
        buf = close_receipt_card(
            title        = result.get("title", "Game"),
            ground_cost  = result.get("ground_cost", 0),
            subsidy      = result.get("subsidy", 0),
            per_head     = result.get("per_head", 0),
            in_count     = result.get("in_count", 0),
            fund_balance = result.get("fund_balance_after", 0),
            balances     = balances,
            money        = (None if _money.upi_ok(cid)       # INR keeps its "Rs.300"
                            else (lambda v: f"{_money.currency_of(cid)} {_money.number(cid, v)}")),
        )
        await bot.send_photo(cid, buf, caption="📊 Balance sheet", disable_notification=True)
    except Exception:
        logging.exception("_send_close_receipt failed")


async def send_dues_reminder(cid: int, weekly: bool = False) -> dict:
    """The reminder, for the weekly job, /remind_dues, /dues and the web page:
    one post that tags everyone who owes, and a push or email only to people a
    tag can't reach. A second one within REMIND_GAP_HOURS is refused, so
    nobody is pinged twice in a day; the weekly one also sits out when an
    admin reminded everyone in the last two days. The weekly one carries the
    dues record file: one message (owner, 2026-12-31).

    Returns {sent, owed, hours_ago (of the last one, when that's why not)}."""
    result = dues_svc.remind_dues(cid)
    owed = len(result["members_owed"])
    ago = dues_svc.reminded_hours_ago(cid)
    if not owed:
        return {"sent": False, "owed": 0, "hours_ago": None}
    if ago is not None and 0 <= ago < (48 if weekly else dues_svc.REMIND_GAP_HOURS):
        return {"sent": False, "owed": owed, "hours_ago": ago}
    dues_svc.stamp_reminded(cid)        # before sending: a retry must not ping twice
    from identity_space import is_local_chat
    if not is_local_chat(cid):
        text, kb = _reminder_view(cid, result)
        sent, foot = await _remind_with_record(cid, text, kb) if weekly else (None, "")
        if sent is None:
            sent = await send_md_fallback(cid, text, reply_markup=kb)
        # Too long for one message: it went out in parts, and stays as posted.
        whole = sent is not None and len(split_for_telegram(text)) == 1
        _follow_reminder(cid, sent.message_id if whole else None, (text, markup_sig(kb)), foot)
    from services import push as push_svc

    async def others():
        for who, text in result["reach"]:
            await push_svc.notify_users(cid, [who], "🔔 Dues reminder", text, tag="dues")
    _spawn(others())
    return {"sent": True, "owed": owed, "hours_ago": None}


async def _remind_with_record(cid: int, text: str, kb) -> tuple:
    """The Sunday reminder on the dues record file: (message, the line about
    the file under it), or (None, "") to send the reminder as plain text."""
    from services import dues_record as record
    try:
        if not record.is_on(cid):
            return None, ""
        record.save(cid)
        foot = record.footnote(cid)
        if not record.fits(text + foot):
            return None, ""             # a long list: the file follows alone (post_weekly)
        return await record.post(cid, text + foot, sunday=True, reply_markup=kb), foot
    except Exception:
        logging.exception("dues reminder: the record file didn't go with it (chat=%s)", cid)
        return None, ""


_REMINDER_KEY = "dues_reminder_post:"    # + chat id → message id of the last reminder[|line about its file]
_reminders: dict = {}                    # chat id → [message id, what it shows, line about its file ("": no file)]


def _reminder_view(cid: int, result: dict):
    from telebot.types import InlineKeyboardMarkup
    from handlers.payment_panel import member_buttons
    kb = InlineKeyboardMarkup(row_width=2)
    member_buttons(kb, cid, owed=bool(result["members_owed"]))
    return result["announcement"], kb


def _follow_reminder(cid: int, mid, drawn=None, foot: str = "") -> None:
    """The one reminder kept up to date in this chat (None: none)."""
    if mid is None:
        _reminders.pop(cid, None)
    else:
        _reminders[cid] = [mid, drawn, foot]
    _db.set_system_config(f"{_REMINDER_KEY}{cid}", f"{mid}|{foot}" if mid and foot else str(mid or ""))


def restore_reminders() -> None:
    """After a restart: each group's last reminder is followed again."""
    for key, value in _db.get_system_configs(_REMINDER_KEY).items():
        mid, _, foot = value.partition("|")
        if mid.isdigit():
            _reminders.setdefault(int(key[len(_REMINDER_KEY):]), [int(mid), None, foot])


def _on_file(text: str, foot: str) -> str:
    """The reminder's text on its file, where there is less room: more people
    owe than when it was sent → whole lines off the end."""
    from services.dues_record import fits
    lines, more = text.split("\n"), ""
    while len(lines) > 1 and not fits("\n".join(lines) + more + foot):
        lines.pop()
        more = "\n…the whole list: /dues"
    return "\n".join(lines) + more + foot


async def sync_reminder(cid: int) -> None:
    """Bring the last reminder in line with the dues, wherever they changed:
    who paid is off it, a part payment shows what is left (owner, 2026-12-28).
    An edit, so nobody is tagged again. Once everyone is settled it is done."""
    entry = _reminders.get(cid)
    if entry is None or not _db.get_or_create_chat(cid).get("dues_enabled"):
        return
    result = dues_svc.remind_dues(cid)
    text, kb = _reminder_view(cid, result)
    now = (text, markup_sig(kb))
    if entry[1] == now or len(split_for_telegram(text)) > 1:
        return
    try:
        if entry[2]:
            await bot.edit_message_caption(_on_file(text, entry[2]), cid, entry[0], reply_markup=kb,
                                           parse_mode="Markdown")
        else:
            await bot.edit_message_text(text, cid, entry[0], reply_markup=kb, parse_mode="Markdown")
    except Exception as e:
        why = str(e).lower()
        if "message to edit not found" in why or "message_id_invalid" in why:
            _follow_reminder(cid, None)              # deleted; never posted again, that would ping
            return
        if "not modified" not in why:
            logging.warning("dues reminder not redrawn (chat=%s msg=%s): %s", cid, entry[0], e)
            return
    entry[1] = now
    if not result["members_owed"] and _reminders.get(cid) is entry:
        _follow_reminder(cid, None)


def reminded_text(ago: float) -> str:
    h = int(ago)
    when = "less than an hour ago" if h < 1 else f"{h} hour{'' if h == 1 else 's'} ago"
    return f"A reminder went out {when}. Nobody is pinged twice in {dues_svc.REMIND_GAP_HOURS} hours."


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("selfpay:"))
async def self_pay_callback(call):
    """"✅ I've paid" under a dues reminder DM — the member reports their own
    payment, as on the web (self-paid mode 'auto'). Only ever touches the
    tapper's own balance, capped at what they owe; announced in the group."""
    try:
        _, gid_s, amount_s = call.data.split(":")
        gid = int(gid_s)
        uid = call.from_user.id
        # Callback data is forgeable: read nothing that would create a chat
        # row for a made-up id. Someone who owes nothing there stops here.
        if _db.get_dues_balance(gid, user_id=uid) <= 0:
            await bot.answer_callback_query(call.id, "✅ You don't owe anything there.", show_alert=True)
            from telebot.types import InlineKeyboardMarkup
            await safe_edit_markup(call.message.chat.id, call.message.message_id, InlineKeyboardMarkup())
            return
        chat = _db.get_or_create_chat(gid)
        if not chat.get("dues_enabled"):
            await bot.answer_callback_query(call.id, "Dues is off for that group now.", show_alert=True)
            return
        if (dues_svc.get_dues_settings(gid).get("dues_self_paid_mode") or "auto") == "off":
            await bot.answer_callback_query(
                call.id, "That group records payments by an admin — ask them to mark you paid.",
                show_alert=True)
            return
        amount = _read_btn_amount(gid, amount_s)
        name = call.from_user.first_name or call.from_user.username or "Member"
        async with manager.get_chat_write_lock(gid):
            result = dues_svc.self_paid(gid, uid, name, amount=amount, source="Telegram")
        await bot.answer_callback_query(call.id, "✅ Recorded")
        from telebot.types import InlineKeyboardMarkup
        await safe_edit_markup(call.message.chat.id, call.message.message_id, InlineKeyboardMarkup())
        try:
            await bot.send_message(call.message.chat.id,
                                   f"✅ Recorded {_money.fmt(gid, result['amount'])} as paid — thanks!")
        except Exception:
            pass
        from handlers.payment_panel import post_payment
        await post_payment(gid, result)
    except Exception as exc:
        logging.exception("self_pay_callback error")
        await reply_error(call.message, exc)


# ── /adjust_dues + /import_dues — backfilling pre-existing balances ──────────

@bot.message_handler(func=lambda m: _cmd(m.text) in ("/adjust_dues", "/adj"))
async def adjust_dues(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /adjust_dues")
        cid = message.chat.id
        _require_dues_enabled(cid)
        args = _parse_args(message.text)
        if len(args) < 2:
            raise parameterMissing(
                "Usage: /adjust_dues <name> <amount> [reason]\n"
                "Positive = they owe more, negative = credit them.\n"
                "Example: /adjust_dues Alice 300 dues from June games"
            )
        # Same scan-for-the-amount approach as /waive so multi-word names work
        # ("Ravi Kumar 300 old dues"). Signed, because a credit is valid here.
        amount_idx = next(
            (i for i, tok in enumerate(args)
             if i > 0 and _money.looks_like_amount(tok)),
            None,
        )
        if amount_idx is None:
            raise incorrectParameter(
                "Add the amount after the name. Example: /adjust_dues Alice 300 old dues"
            )
        name = " ".join(args[:amount_idx])
        amount = _money.parse(cid, args[amount_idx])
        reason = " ".join(args[amount_idx + 1:])

        async with manager.get_chat_write_lock(cid):
            r = dues_svc.adjust_dues(
                cid, name, amount, reason,
                message.from_user.id,
                message.from_user.first_name or "Admin",
            )

        sign = "+" if r["amount"] > 0 else "−"
        lines = [
            f"🧾 *Dues adjusted* — {_esc_md(dues_svc.name_of(cid, r))}",
            f"{sign}{_money.fmt(cid, abs(r['amount']))} · {_esc_md(r['reason'])}",
            f"Balance now: *{_money.fmt(cid, r['balance'])}*",
        ]
        if r["is_new_name"]:
            lines.append(
                f"\n_New name — nobody known matched '{_esc_md(r['member_name'])}'._ "
                f"_If that's a typo, adjust it back to zero or merge it in the web panel._"
            )
        await _post_saved(cid, "\n".join(lines))
    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda m: _cmd(m.text) == "/import_dues")
async def import_dues(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Admin only: /import_dues")
        cid = message.chat.id
        _require_dues_enabled(cid)

        payload = _import_lines(message.text)
        if not payload.strip():
            raise parameterMissing(
                "Dues from before this group used the bot. They are added to what people owe now, "
                "so leave out anything the bot already shows.\n\n"
                "One person per line under the command (minus: they are owed):\n\n"
                "/import_dues\n"
                "Alice 300 June games\n"
                "Ravi Kumar 150\n"
                "Bob -50 overpaid\n\n"
                "All to be paid to one person? Say who first, tagged or with a UPI ID:\n/import_dues @sanat\n/import_dues Sanat sanat@upi\n\n"
                "You see what it does to each balance first, and nothing is added until you confirm."
            )
        text, kb = _import_view(cid, payload, _import_to(message))
        await send_md_fallback(cid, text, reply_markup=kb, reply_to_message_id=message.message_id)
    except Exception as e:
        await reply_error(message, e)


def _import_lines(text) -> str:
    """The lines under /import_dues."""
    return "\n".join((text or "").splitlines()[1:])


def _import_to(message) -> str:
    """Who gets the money: what follows /import_dues on its own line. Someone
    tagged without a username comes as an entity, read by their id."""
    first = ((message.text or "").splitlines() or [""])[0]
    raw, entities = first.encode("utf-16-le"), getattr(message, "entities", None)
    for e in entities if isinstance(entities, (list, tuple)) else ():
        if e.type == "text_mention" and e.user and (e.offset + e.length) * 2 <= len(raw):
            raw = raw[:e.offset * 2] + f"id:{e.user.id}".encode("utf-16-le") + raw[(e.offset + e.length) * 2:]
            break
    words = raw.decode("utf-16-le").split()[1:]
    return " ".join(words[1:] if words[:1] and words[0].lower() == "preview" else words)


def _import_view(cid: int, payload: str, pay_to: str = ""):
    """What the list would do to each balance, and the two buttons. The list
    itself stays in the admin's message, which this one answers: nothing to
    remember, so a restart in between costs nothing."""
    from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup
    r = dues_svc.import_dues(cid, payload, 0, "", preview=True, pay_to=pay_to)
    lines = [f"📥 *Old balances* — {r['count']} to add, nothing saved yet", f"💳 {r['to_line_md']}", ""]
    lines += [f"• {_esc_md(e['line'])}" + (f" ({_esc_md(e['reason'])})" if e["reason"] else "") for e in r["entries"]]
    new = [e for e in r["entries"] if e["is_new_name"]]
    if new:
        lines += ["", "⚠️ Not known here, each becomes a new person: " + ", ".join(
            _esc_md(e["label"]) + (f" (did you mean {_esc_md(e['similar'])}?)" if e["similar"] else "") for e in new)]
    lines += ["", f"This is added to what they owe now. {dues_svc.FUND} doesn't change."]
    kb = InlineKeyboardMarkup(row_width=2)
    kb.row(InlineKeyboardButton(f"✅ Add these {r['count']}" if r["count"] > 1 else "✅ Add it",
                                callback_data=f"dues_import:{r['check']}"),
           InlineKeyboardButton("✖ Cancel", callback_data="dues_import:no"))
    return "\n".join(lines), kb


_imported: dict = {}       # (chat id, message id) of lists already added: a second tap leaves the result alone


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("dues_import:"))
async def import_dues_callback(call):
    try:
        cid, mid = call.message.chat.id, call.message.message_id
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(call.id, "⛔ Only admins can add balances", show_alert=True)
            return
        _require_dues_enabled(cid)
        check = call.data.split(":", 1)[1]
        from telebot.types import InlineKeyboardMarkup
        if (cid, mid) in _imported:
            await bot.answer_callback_query(call.id, "✅ Already added.")
            return
        if check == "no":
            await bot.answer_callback_query(call.id, "Nothing was added.")
            await safe_edit_text(cid, mid, "✖ Old balances: cancelled, nothing was added.",
                                 reply_markup=InlineKeyboardMarkup())
            return
        asked = getattr(call.message, "reply_to_message", None)
        listed = getattr(asked, "text", None) if asked else None
        payload, pay_to = _import_lines(listed), _import_to(asked) if listed else ""
        if not payload.strip():
            await bot.answer_callback_query(
                call.id, "The message with the list is gone. Send /import_dues with it again. Nothing was added.",
                show_alert=True)
            return
        try:
            async with manager.get_chat_write_lock(cid):
                r = dues_svc.import_dues(cid, payload, call.from_user.id,
                                         call.from_user.first_name or "Admin", check=check, pay_to=pay_to)
                _imported[(cid, mid)] = True
                while len(_imported) > 200:
                    _imported.pop(next(iter(_imported)))
        except staleAmount as e:
            if (cid, mid) in _imported:         # two taps at once: the first one added it
                await bot.answer_callback_query(call.id, "✅ Already added.")
                return
            await bot.answer_callback_query(call.id, str(e)[:200], show_alert=True)
            text, kb = _import_view(cid, payload, pay_to)
            if len(split_for_telegram(text)) == 1:
                await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")
            else:               # too long to draw again in place
                await safe_edit_text(cid, mid, "📥 Old balances: send /import_dues with the list again.",
                                     reply_markup=InlineKeyboardMarkup())
            return
        await bot.answer_callback_query(call.id, f"✅ {r['count']} added")
        # The list becomes the result: one message, kept in the chat's history.
        said = r["announcement"]
        if len(split_for_telegram(said)) > 1 or not await safe_edit_text(
                cid, mid, said, reply_markup=InlineKeyboardMarkup(), parse_mode="Markdown"):
            await safe_edit_markup(cid, mid, InlineKeyboardMarkup())
            await _post_saved(cid, said)
    except Exception as e:
        logging.exception("import_dues_callback error")
        await reply_error(call.message, e)
