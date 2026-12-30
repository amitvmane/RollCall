"""My dues in a private chat with the bot: every group, game by game, whom to
pay with a QR for the exact amount, and "I've paid" (owner, 2026-12-30).

/my_dues, /dues or t.me/<bot>?start=dues, one message that updates as you tap.
A payment recorded here is posted in the group like any other
(payment_panel.post_payment), and whoever has opened this once is told here
about every payment recorded for them, whoever noted it (tell_payer) — nobody
else, a bot must not write first.

Every tap checks again that the person belongs to that group. Callback data
({g} group id, {game} rollcall id, 0 = owed for no game, "a" = everything):
  mydues:h                 — all groups
  mydues:g:{g}             — one group
  mydues:r:{g}:{game}      — one game
  mydues:q:{g}:{game}:{i}  — QR for the i-th person to pay
  mydues:p:{g}:{game}      — paid? asks
  mydues:y:{g}:{game}:{amount} — yes, record it
  mydues:l:{g}             — latest entries
"""
import logging

from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

import db
import money as _money
from bot_state import bot, reply_error, safe_edit_text, send_md_fallback, _esc_md, _telegram_status
from rollcall_manager import manager
from exceptions import insufficientPermissions, staleAmount
from services import dues as dues_svc
from services import my_dues as mine

_KNOWN = "dues_dm:"      # + user id: they opened this, so the bot may write to them
_MAX_ROWS = 40


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text[:64], callback_data=f"mydues:{data}")


def private_link() -> str | None:
    """Opens this screen from a group's message."""
    name = _telegram_status.get("bot_username")
    return f"https://t.me/{name.lstrip('@')}?start=dues" if isinstance(name, str) and name.strip("@") else None


def _state(cid: int, balance: int) -> str:
    return (f"you owe {_money.fmt(cid, balance)}" if balance > 0 else
            f"{_money.fmt(cid, -balance)} in credit" if balance < 0 else "all settled ✅")


def _home(uid: int):
    groups = mine.groups(uid)
    kb = InlineKeyboardMarkup(row_width=1)
    if not groups:
        return ("💰 *My dues*\n\nNone of your groups with me uses dues yet. If one does, send any message there "
                "once, then open this again."), kb
    if len(groups) == 1:
        return _group(uid, groups[0], alone=True)
    lines = ["💰 *My dues*", ""]
    for g in groups[:_MAX_ROWS]:
        lines.append(f"• {_esc_md(g['name'])}: {_state(g['chat_id'], g['balance'])}")
        kb.row(_btn(f"{_money.fmt(g['chat_id'], g['balance'])} · {g['name']}" if g["balance"] > 0 else g["name"],
                    f"g:{g['chat_id']}"))
    return "\n".join(lines), kb


def _split(cid: int, share: int, fines: int) -> str:
    """"game fee ₹100 + penalty ₹50"."""
    return " + ".join(([f"game fee {_money.fmt(cid, share)}"] if share else [])
                      + ([f"penalty {_money.fmt(cid, fines)}"] if fines else []))


def _group(uid: int, g: dict, alone: bool = False):
    cid, balance = g["chat_id"], g["balance"]
    kb = InlineKeyboardMarkup(row_width=1)
    lines = [f"💰 *{_esc_md(g['name'])}*"]
    if balance > 0:
        games = mine.games(cid, uid)
        fees, fines = sum(x["share"] for x in games), sum(x["fines"] for x in games)
        lines += [f"You owe *{_money.fmt(cid, balance)}*", f"🏟 Game fees: {_money.fmt(cid, fees)}",
                  f"⚠️ Penalties: {_money.fmt(cid, fines)}", ""]
        for x in games[:_MAX_ROWS]:
            if len(games) <= 12:
                lines.append(f"• {_esc_md(x['on'])}: {_money.fmt(cid, x['amount'])}")
            kb.row(_btn(f"{_money.fmt(cid, x['amount'])} · {x['on']}", f"r:{cid}:{x['rollcall_id']}"))
        lines.append("Tap a game to see whom to pay and get the QR code." if _money.upi_ok(cid)
                     else "Tap a game to see whom to pay.")
        if len(games) > 1:
            kb.row(_btn(f"✅ I've paid everything, {_money.fmt(cid, balance)}", f"p:{cid}:a"))
    elif balance < 0:
        why = dues_svc.credit_reason(cid, uid)
        lines.append(f"🟢 {_money.fmt(cid, -balance)} in credit{f': {_esc_md(why)}' if why else ''}.\n"
                     "It comes off your next game by itself.")
    else:
        lines.append("✅ All settled, you owe nothing.")
    kb.row(_btn("📜 My history", f"l:{cid}"), *([] if alone else [_btn("⬅ All groups", "h")]))
    return "\n".join(lines), kb


def _id(game: str) -> int | None:
    return None if game == "a" else int(game)


def _game(uid: int, g: dict, game: str, note: str = ""):
    cid = g["chat_id"]
    kb = InlineKeyboardMarkup(row_width=1)
    x = next((x for x in mine.games(cid, uid) if str(x["rollcall_id"]) == game), None)
    if x is None:
        kb.row(_btn("⬅ Back", f"g:{cid}"))
        return f"{note}✅ Nothing is left to pay for this game.", kb
    lines = [f"{note}🏟 *{_esc_md(x['on'])}*", _esc_md(g["name"]), "", f"You owe *{_money.fmt(cid, x['amount'])}*"]
    if x["fines"]:
        lines.append(_split(cid, x["share"], x["fines"]))
    lines.append("")
    for i, p in enumerate(x["payees"]):
        amount = _money.fmt(cid, p["amount"])
        lines.append(f"💳 {amount} to {_esc_md(p['to'])}" + (f"\n`{p['upi']}`" if p["upi"] else ": ask how to pay"))
        if p["upi"] and _money.upi_ok(cid):
            kb.row(_btn(f"📱 QR: {amount} to {p['to']}", f"q:{cid}:{game}:{i}"))
    if mine.may_record(cid):
        kb.row(_btn(f"✅ I've paid {_money.fmt(cid, x['amount'])}", f"p:{cid}:{game}"))
    else:
        lines.append("\nAn admin records payments in this group.")
    kb.row(_btn("⬅ Back", f"g:{cid}"))
    return "\n".join(lines), kb


def _history(uid: int, g: dict):
    cid = g["chat_id"]
    lines = [f"📜 *My history* — {_esc_md(g['name'])}", ""]
    entries = db.get_dues_entries(cid, user_id=uid, limit=20)
    for e in entries:
        lines.append(f"{str(e.get('created_at', ''))[:10]}  {'+' if e['amount'] > 0 else ''}"
                     f"{_money.fmt(cid, e['amount'])} {_esc_md(dues_svc.entry_text(e, cid))}")
    if not entries:
        lines.append("No entries yet.")
    kb = InlineKeyboardMarkup(row_width=1)
    kb.row(_btn("⬅ Back", f"g:{cid}"))
    return "\n".join(lines), kb


async def open_private(message) -> None:
    uid = message.from_user.id
    db.set_system_config(f"{_KNOWN}{uid}", "1")
    text, kb = _home(uid)
    await send_md_fallback(message.chat.id, text, reply_markup=kb)


@bot.message_handler(func=lambda m: m.text is not None and m.chat.type == "private"
                     and m.text.lower().split() == ["/start", "dues"])
async def start_dues(message):
    try:
        await open_private(message)
    except Exception as e:
        await reply_error(message, e)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("mydues:"))
async def my_dues_callback(call):
    try:
        uid, mid, dm = call.from_user.id, call.message.message_id, call.message.chat.id
        if call.message.chat.type != "private":      # one person's money: never in a group
            await bot.answer_callback_query(call.id, "Open me in a private chat for this.", show_alert=True)
            return
        kind, *rest = call.data.split(":")[1:]

        async def show(view, note=None, alert=False):
            await bot.answer_callback_query(call.id, note and note[:200], show_alert=alert)
            await safe_edit_text(dm, mid, view[0], reply_markup=view[1], parse_mode="Markdown")
        if kind == "h":
            await show(_home(uid))
            return
        groups = mine.groups(uid)
        g = next((x for x in groups if str(x["chat_id"]) == rest[0]), None)
        if g is None:
            await show(_home(uid), "You're no longer in that group, or it doesn't use dues now.", True)
            return
        cid = g["chat_id"]
        game = rest[1] if len(rest) > 1 else ""
        if game and game != "a" and not game.isdigit():
            await show(_group(uid, g, alone=len(groups) == 1))
            return
        if kind == "l":
            await show(_history(uid, g))
        elif kind == "r":
            await show(_game(uid, g, game))
        elif kind == "q":
            owed = mine.owed(cid, uid, _id(game))
            p = owed[int(rest[2])] if int(rest[2]) < len(owed) else None
            if p is None or not p["upi"]:
                await show(_game(uid, g, game), "The amounts changed. Look again.", True)
                return
            await bot.answer_callback_query(call.id)
            from utils.card_gen import qr_png
            what = next((x["on"] for x in mine.games(cid, uid) if str(x["rollcall_id"]) == game), "All my dues")
            await bot.send_photo(dm, qr_png(p["upi"], _money.number(cid, p["amount"])), parse_mode="Markdown",
                                 caption=f"🏟 {_esc_md(what)}\n💳 {_money.fmt(cid, p['amount'])} to {_esc_md(p['to'])}\n`{p['upi']}`")
        elif kind == "p":
            await show(_ask(uid, g, game))
        elif kind == "y":
            await _record(call, uid, g, game, rest[2], show, alone=len(groups) == 1)
        else:
            await show(_group(uid, g, alone=len(groups) == 1))
    except Exception as exc:
        logging.exception("my_dues_callback error")
        await reply_error(call.message, exc)


def _ask(uid: int, g: dict, game: str):
    """Paid? The amount is in the button, and checked again when tapped."""
    from handlers.dues import _btn_amount
    cid = g["chat_id"]
    amount = sum(p["amount"] for p in mine.owed(cid, uid, _id(game)))
    back = f"g:{cid}" if game == "a" else f"r:{cid}:{game}"
    kb = InlineKeyboardMarkup(row_width=1)
    if amount <= 0:
        kb.row(_btn("⬅ Back", f"g:{cid}"))
        return "✅ Nothing is left to pay here.", kb
    if not mine.may_record(cid):
        kb.row(_btn("⬅ Back", back))
        return "An admin records payments in this group. Ask one to mark you paid.", kb
    kb.row(_btn(f"✅ Yes, I paid {_money.fmt(cid, amount)}", f"y:{cid}:{game}:{_btn_amount(cid, amount)}"))
    kb.row(_btn("⬅ Not yet", back))
    lines = [f"Did you pay {_money.fmt(cid, amount)}?", ""]
    lines += [f"• {_money.fmt(cid, p['amount'])} to {_esc_md(p['to'])}" for p in dues_svc.receivers(mine.owed(cid, uid, _id(game)))]
    lines.append(f"\nIt will be posted in {_esc_md(g['name'])}.")
    return "\n".join(lines), kb


async def _record(call, uid: int, g: dict, game: str, shown: str, show, alone: bool) -> None:
    from handlers.dues import _read_btn_amount
    from handlers.payment_panel import post_payment, sync_panels
    cid, amount = g["chat_id"], _read_btn_amount(g["chat_id"], shown)
    info = db.get_member_display_info(cid, uid) or {}
    name = info.get("first_name") or call.from_user.first_name or call.from_user.username or "Member"
    try:
        async with manager.get_chat_write_lock(cid):
            result = mine.record(cid, uid, name, "private chat", _id(game), shown=amount)
    except (staleAmount, insufficientPermissions) as exc:
        await show(_ask(uid, g, game), str(exc), True)
        return
    left = db.get_dues_balance(cid, user_id=uid)
    text, kb = _group(uid, {**g, "balance": left}, alone)
    await show((f"✅ {_money.fmt(cid, amount)} recorded and posted in the group. Thanks!\n\n{text}", kb), "✅ Recorded")
    await post_payment(cid, result, tell=False)
    await sync_panels(cid)


async def tell_payer(cid: int, result: dict) -> None:
    """A payment was recorded for someone: say so in their private chat, if
    they have opened it. Never fails the payment."""
    uid, amount = result.get("user_id"), result.get("amount") or 0
    try:
        if uid is None or not amount or not db.get_system_config(f"{_KNOWN}{uid}"):
            return
        group = _esc_md((db.get_or_create_chat(cid) or {}).get("group_name") or "your group")
        balance = db.get_dues_balance(cid, user_id=uid)
        by = result.get("by")
        what = (f"✅ Your payment of {_money.fmt(cid, amount)} is recorded" if amount > 0
                else f"💸 {_money.fmt(cid, -amount)} was paid back to you")
        kb = InlineKeyboardMarkup(row_width=1)
        kb.row(_btn("💰 My dues", f"g:{cid}"))
        await bot.send_message(uid, f"{what} — {group}" + (f", {_esc_md(result['went_to'])}" if result.get("went_to") else "")
                               + (f", noted by {_esc_md(by)}" if by else "")
                               + f".\nNow: {_state(cid, balance)}", parse_mode="Markdown",
                               reply_markup=kb, disable_notification=True)
    except Exception as e:
        logging.warning("payment saved, player %s not told privately: %s", uid, e)
        if any(x in str(e).lower() for x in ("blocked", "chat not found", "can't initiate", "deactivated")):
            db.set_system_config(f"{_KNOWN}{uid}", "")
