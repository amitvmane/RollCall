"""
Inline payment-marking panel — bare /mark_paid with no arguments.

Lists everyone in the chat with an outstanding balance (group-wide — dues
balances are cumulative across games/penalties/waivers, not scoped to one
rollcall). Tap a name to mark it paid in full (one tap), mark a partial
amount (reply with a number), or view their recent ledger history to see
how the balance accumulated.

The existing `/mark_paid <name> [amount]` command form is untouched — this
panel only appears when /mark_paid is called with no arguments.

Resolution note: full/partial payment both go through the same
dues_svc.mark_paid(token=member_name, ...) the command form uses, which
re-resolves the name via _resolve_member rather than using the already-known
user_id from this panel's snapshot — so the same rare ambiguity the command
form has (two active members sharing a first name) can still surface here.
Not changed, per the decision to keep mark_paid's existing behavior as-is.

Callback data prefixes ({key} is the row's stable identity, see _row_key):
  pay_pick:{idx}:{key}     — select a player from the list
  pay_full:{idx}:{key}     — mark their full balance as paid
  pay_to:{idx}:{key}:{who}:{p|a} — paid to that collector (user id) or the
                             fund ("f"): just their part, or everything
  pay_partial:{idx}:{key}  — prompt for a partial amount (reply)
  pay_history:{idx}:{key}  — show their recent ledger entries
  pay_back:{idx}:{key}     — history view -> back to player-action view
  pay_tolist               — player-action view -> back to the list

The index alone is not trusted: every refresh re-sorts session.balances, so
a button rendered before another admin's tap could point at a different
member by the time it is pressed. The key pins the member the button was
drawn for; the row is re-found by key (inside the write lock for payments).
"""
import asyncio
import logging
import zlib
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

import db
from bot_state import (
    bot, reply_error, safe_edit_text, safe_edit_markup, send_md_fallback, markup_sig,
    _esc_md, _pending_payment_input, _prune_pending, _pending_live, is_chat_admin,
)
from rollcall_manager import manager
from services import dues as dues_svc
import money as _money

_MAX_SESSIONS = 64
_MAX_LISTED = 20   # no pagination in this round — same scope boundary as the settle_dues picker


# ── Session state ─────────────────────────────────────────────────────────────

@dataclass
class _PaymentSession:
    chat_id: int
    balances: List[dict]  # [{"user_id":.., "member_name":.., "balance":..}, ...] index-stable
    more: int = 0                   # how many owe beyond the ones listed
    home: bool = False              # inside the /dues message: a way back
    drawn: Optional[tuple] = None   # (text, keyboard) of the list on screen; None = on a person

# keyed by (chat_id, message_id)
_sessions: Dict[tuple, _PaymentSession] = {}


# ── Panel builders ────────────────────────────────────────────────────────────

def _row_key(row: dict) -> str:
    """Short, stable identity for callback data (64-byte limit): u<uid> for a
    real user, n<crc32> of the lower-cased name for a proxy."""
    if row.get("user_id") is not None:
        return f"u{row['user_id']}"
    return "n%08x" % (zlib.crc32((row.get("member_name") or "").lower().encode()) & 0xFFFFFFFF)


def _resolve_row(session: "_PaymentSession", idx: int, key: str):
    """The row the button was rendered for, or None if it left the list."""
    if 0 <= idx < len(session.balances) and _row_key(session.balances[idx]) == key:
        return idx, session.balances[idx]
    for i, row in enumerate(session.balances):
        if _row_key(row) == key:
            return i, row
    return None


def _fmt_balance_label(chat_id: int, row: dict) -> str:
    return f"{row.get('label') or row['member_name']} — {_money.fmt(chat_id, row['balance'])}"[:64]


def _list_view(session: "_PaymentSession") -> Tuple[str, InlineKeyboardMarkup]:
    kb = InlineKeyboardMarkup(row_width=2)
    labels = [_fmt_balance_label(session.chat_id, row) for row in session.balances]
    # Two a row when they fit a phone: 18 rows of names filled the screen.
    cols = 2 if all(len(x) <= 20 for x in labels) else 1
    buttons = [InlineKeyboardButton(x, callback_data=f"pay_pick:{i}:{_row_key(session.balances[i])}")
               for i, x in enumerate(labels)]
    for i in range(0, len(buttons), cols):
        kb.row(*buttons[i:i + cols])
    if session.home:
        kb.row(InlineKeyboardButton("⬅ Dues", callback_data="dueshub:home"))
    if not session.balances:
        return "✅ No outstanding balances — everyone has paid.", kb
    more = (f"\n(+{session.more} more — /mark\\_paid <name>, or the full ledger in /dues)"
            if session.more else "")
    return f"💰 *Who still owes* — tap a name to mark paid:{more}", kb


def _player_action_view(session: "_PaymentSession", idx: int) -> Tuple[str, InlineKeyboardMarkup]:
    row = session.balances[idx]
    key = _row_key(row)
    text = f"💰 *{_esc_md(row.get('label') or row['member_name'])}* owes {_money.fmt(session.chat_id, row['balance'])}\nMark as paid:"
    kb = InlineKeyboardMarkup(row_width=2)
    cid = session.chat_id
    owed = dues_svc.payees(cid, row["user_id"], row["member_name"] if row["user_id"] is None else None)
    collectors = [p for p in owed if p["receiver_uid"] is not None]
    if len(owed) > 1:
        text += "\n" + "\n".join(
            f"• {_money.fmt(cid, p['amount'])} to {_esc_md(p['receiver_name'] or 'the fund')} — "
            + ", ".join(_esc_md(x["label"]) for x in p["parts"]) for p in owed)
    if collectors:
        # Who got the money: it comes off what the group owes that collector.
        text = text.replace("\nMark as paid:", "\nWho received it?")
        full = _money.fmt(cid, row["balance"])

        def to(label, who, how):
            return InlineKeyboardButton(label[:64], callback_data=f"pay_to:{idx}:{key}:{who}:{how}")
        if len(owed) > 1:
            kb.add(InlineKeyboardButton(f"✅ {full}: each their part", callback_data=f"pay_full:{idx}:{key}"))
            for p in owed:
                kb.add(to(f"✅ {_money.fmt(cid, p['amount'])} → {p['receiver_name'] or 'fund'}",
                          p["receiver_uid"] or "f", "p"))
        for p in collectors:
            kb.add(to(f"{'All ' if len(owed) > 1 else '✅ '}{full} → {p['receiver_name']}", p["receiver_uid"], "a"))
        kb.add(to(f"🏦 {'All ' if len(owed) > 1 else ''}{full} → fund", "f", "a"))
        kb.add(InlineKeyboardButton("✏️ Another amount", callback_data=f"pay_partial:{idx}:{key}"))
    else:
        kb.add(
            InlineKeyboardButton(f"✅ Full {_money.fmt(cid, row['balance'])}", callback_data=f"pay_full:{idx}:{key}"),
            InlineKeyboardButton("✏️ Partial", callback_data=f"pay_partial:{idx}:{key}"),
        )
    kb.row(
        InlineKeyboardButton("📜 History", callback_data=f"pay_history:{idx}:{key}"),
        InlineKeyboardButton("⬅ Back", callback_data="pay_tolist"),
    )
    return text, kb


def _history_view(session: "_PaymentSession", idx: int) -> Tuple[str, InlineKeyboardMarkup]:
    row = session.balances[idx]
    entries = db.get_dues_entries(
        session.chat_id,
        user_id=row["user_id"],
        member_name=row["member_name"] if row["user_id"] is None else None,
        limit=10,
    )
    lines = [f"📜 *{_esc_md(row.get('label') or row['member_name'])}* — recent entries:"]
    if not entries:
        lines.append("_No ledger entries found._")
    for e in entries:
        sign = "+" if e["amount"] > 0 else ""
        ts = str(e.get("created_at", ""))[:10]
        lines.append(f"  {sign}{_money.fmt(session.chat_id, e['amount'])} {_esc_md(dues_svc.entry_text(e))} [{ts}]")
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(InlineKeyboardButton("⬅ Back", callback_data=f"pay_back:{idx}:{_row_key(row)}"))
    return "\n".join(lines), kb


# ── Public API ────────────────────────────────────────────────────────────────

async def send_payment_panel(chat_id: int, mid: Optional[int] = None) -> None:
    """Send the payment-marking panel — bare /mark_paid, and right after a
    game is settled ("who still owes"). Updates in place as people are marked
    paid. mid — draw it in that message (the /dues one)."""
    session = _PaymentSession(chat_id=chat_id, balances=[], home=mid is not None)
    text, kb = _list_now(session)
    session.drawn = (text, markup_sig(kb))
    from handlers.dues_hub import release
    release(chat_id, mid)
    if mid is not None:
        _sessions[(chat_id, mid)] = session
    if mid is None or not await safe_edit_text(chat_id, mid, text, reply_markup=kb, parse_mode="Markdown"):
        _sessions.pop((chat_id, mid), None)
        sent = await bot.send_message(chat_id, text, parse_mode="Markdown", reply_markup=kb)
        _sessions[(chat_id, sent.message_id)] = session
    while len(_sessions) > _MAX_SESSIONS:
        _sessions.pop(next(iter(_sessions)))


# One "Payments" message per chat, added to as people pay — a message each
# buried the chat after a game (owner, 2026-12-27). Every payment is still in
# the group's history, which is what the ledger could be rebuilt from.
# chat id → {mid, lines, total, at}. In memory: a restart starts a new one.
_receipts: Dict[int, dict] = {}
_receipt_locks: Dict[int, asyncio.Lock] = {}
_RECEIPT_WINDOW_S = 12 * 3600
_RECEIPT_MAX_CHARS = 3500


async def post_payment(cid: int, result: dict) -> bool:
    """Put one recorded payment (mark_paid / self_paid result) in the chat,
    without a notification. True when it was added to a message already
    there — a typed command then still needs its own sign that it worked."""
    line = result.get("receipt") or result["announcement"]
    async with _receipt_locks.setdefault(cid, asyncio.Lock()):
        now = datetime.now().timestamp()
        book = _receipts.get(cid)
        if book and now - book["at"] < _RECEIPT_WINDOW_S:
            lines = book["lines"] + [line]
            total = book["total"] + (result.get("amount") or 0)
            text = f"💰 *Payments* — {len(lines)}, {_money.fmt(cid, total)} in all\n" + "\n".join(lines)
            if len(text) <= _RECEIPT_MAX_CHARS and await safe_edit_text(
                    cid, book["mid"], text, parse_mode="Markdown"):
                book.update(lines=lines, total=total)
                return True
        # First one, a full or old message, or it can't be edited (deleted).
        _receipts.pop(cid, None)
        sent = await send_md_fallback(cid, f"💰 *Payments*\n{line}", disable_notification=True)
        _receipts[cid] = {"mid": sent.message_id, "lines": [line],
                          "total": result.get("amount") or 0, "at": now}
        return False


async def _payment_role(call):
    """'admin', 'collector' (anyone who has collected for this group — the
    same people /mark_paid <name> already trusts), or None after refusing."""
    cid = call.message.chat.id
    if await is_chat_admin(cid, call.from_user.id):
        return "admin"
    if db.has_ever_been_collector(cid, call.from_user.id):
        return "collector"
    await bot.answer_callback_query(
        call.id, "⛔ Only admins or the collector can mark payments", show_alert=True
    )
    return None


def _list_now(session: "_PaymentSession") -> Tuple[str, InlineKeyboardMarkup]:
    owed = [b for b in dues_svc.all_dues(session.chat_id, nonzero_only=True)["balances"]
            if b["balance"] > 0]
    session.balances, session.more = owed[:_MAX_LISTED], max(0, len(owed) - _MAX_LISTED)
    return _list_view(session)


async def _refresh_list(cid: int, mid: int, session: "_PaymentSession") -> None:
    text, kb = _list_now(session)
    session.drawn = (text, markup_sig(kb))
    await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")


async def sync_panels(cid: int) -> None:
    """Bring this chat's "Who still owes" lists up to date with the ledger —
    a payment marked on the web, by /mark_paid or on another of these
    panels. Only a panel showing the list (not one open on a person), and
    only when what it shows changed."""
    for (c, mid), session in list(_sessions.items()):
        if c != cid or session.drawn is None:
            continue
        # Don't re-sort the list under a tap in flight: a person picked from
        # it is re-found by key (_resolve_row), so a redraw is safe anyway.
        balances_before = session.balances
        text, kb = _list_now(session)
        if (text, markup_sig(kb)) == session.drawn:
            session.balances = balances_before
            continue
        session.drawn = (text, markup_sig(kb))
        await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")


# ── Callback handler ──────────────────────────────────────────────────────────

@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("pay_"))
async def payment_panel_callback(call):
    try:
        cid  = call.message.chat.id
        mid  = call.message.message_id
        data = call.data

        role = await _payment_role(call)
        if role is None:
            return

        session = _sessions.get((cid, mid))
        if session is None:
            await bot.answer_callback_query(call.id, "Panel expired — run /mark_paid again.")
            return

        if data == "pay_tolist":
            # Refresh — someone may have been marked paid since the panel opened.
            await _refresh_list(cid, mid, session)
            await bot.answer_callback_query(call.id)
            return

        parts = data.split(":")
        try:
            idx, key = int(parts[1]), parts[2]
        except (IndexError, ValueError):
            await bot.answer_callback_query(call.id, "That entry is stale — go back to the list.")
            return
        found = _resolve_row(session, idx, key)
        if found is None:
            await bot.answer_callback_query(call.id, "That entry is stale — go back to the list.")
            return
        idx, _ = found

        if data.startswith("pay_pick:"):
            session.drawn = None   # on one person now: live_sync leaves it alone
            text, kb = _player_action_view(session, idx)
            await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")
            await bot.answer_callback_query(call.id)

        elif data.startswith(("pay_full:", "pay_to:")):
            receiver = how = None
            if data.startswith("pay_to:"):
                try:
                    receiver, how = ("fund" if parts[3] == "f" else int(parts[3])), parts[4]
                except (IndexError, ValueError):
                    await bot.answer_callback_query(call.id, "That entry is stale — go back to the list.")
                    return
            actor = call.from_user
            actor_name = actor.first_name or actor.username or "Admin"
            async with manager.get_chat_write_lock(cid):
                # Re-find the member INSIDE the lock — a refresh may have
                # re-sorted the list since this button was drawn.
                found = _resolve_row(session, idx, key)
                if found is None:
                    await bot.answer_callback_query(
                        call.id, "That entry is stale — go back to the list.")
                    return
                row = found[1]
                known = row["user_id"] if row["user_id"] is not None else row["member_name"]
                amount = None
                if receiver is not None:
                    owed = dues_svc.payees(cid, row["user_id"],
                                           row["member_name"] if row["user_id"] is None else None)
                    part = next((p for p in owed if (p["receiver_uid"] or "fund") == receiver), None)
                    if how == "p" and part is None:
                        await bot.answer_callback_query(call.id, "That entry is stale — go back to the list.")
                        return
                    amount = part["amount"] if how == "p" else None
                result = dues_svc.mark_paid(
                    cid, row["member_name"], actor.id, actor_name,
                    receiver=receiver, amount=amount, is_admin=role == "admin", known_identity=known,
                )
            await post_payment(cid, result)
            await _refresh_list(cid, mid, session)
            await bot.answer_callback_query(call.id, "✅ Marked paid")

        elif data.startswith("pay_partial:"):
            session.drawn = None   # on one person now: live_sync leaves it alone
            row = session.balances[idx]
            _prune_pending(_pending_payment_input)
            _pending_payment_input[(cid, call.from_user.id)] = {
                "member_name": row["member_name"], "user_id": row["user_id"], "mid": mid,
                "is_admin": role == "admin", "_ts": datetime.now().timestamp(),
            }
            await bot.answer_callback_query(call.id)
            await safe_edit_text(
                cid, mid,
                f"✏️ Reply with the amount ({_money.symbol(session.chat_id).strip()}) *{_esc_md(row['member_name'])}* paid.",
                parse_mode="Markdown",
            )
            await safe_edit_markup(cid, mid, InlineKeyboardMarkup())

        elif data.startswith("pay_history:"):
            session.drawn = None   # on one person now: live_sync leaves it alone
            text, kb = _history_view(session, idx)
            await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")
            await bot.answer_callback_query(call.id)

        elif data.startswith("pay_back:"):
            session.drawn = None   # on one person now: live_sync leaves it alone
            text, kb = _player_action_view(session, idx)
            await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")
            await bot.answer_callback_query(call.id)

        else:
            await bot.answer_callback_query(call.id)

    except Exception as exc:
        logging.exception("payment_panel_callback error")
        try:
            await bot.answer_callback_query(call.id, "Error — try /mark_paid <name> manually.")
        except Exception:
            pass  # already logged above; nothing more useful to do if even the alert fails
        await reply_error(call.message, exc)


def _is_payment_reply(m) -> bool:
    return (m.from_user is not None
            and m.text is not None
            and _pending_live(_pending_payment_input, (m.chat.id, m.from_user.id))
            and _money.looks_like_amount(m.text.strip())
            and not m.text.strip().startswith(("-", "−")))


@bot.message_handler(func=_is_payment_reply)
async def payment_partial_reply(message):
    try:
        cid = message.chat.id
        uid = message.from_user.id
        pending = _pending_payment_input.pop((cid, uid), None)
        if not pending:
            return
        amount = _money.parse(cid, message.text.strip())
        actor_name = message.from_user.first_name or message.from_user.username or "Admin"
        pending_uid = pending.get("user_id")
        known = pending_uid if pending_uid is not None else pending["member_name"]

        async with manager.get_chat_write_lock(cid):
            result = dues_svc.mark_paid(
                cid, pending["member_name"], uid, actor_name,
                amount=amount, is_admin=bool(pending.get("is_admin")), known_identity=known,
            )
        await post_payment(cid, result)

        mid = pending.get("mid")
        session = _sessions.get((cid, mid)) if mid is not None else None
        if session is not None:
            await _refresh_list(cid, mid, session)
    except Exception as e:
        await reply_error(message, e)
