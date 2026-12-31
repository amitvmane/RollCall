"""
Inline payment-marking panel — bare /mark_paid with no arguments.

Lists everyone in the chat with an outstanding balance (group-wide — dues
balances are cumulative across games/penalties/waivers, not scoped to one
rollcall). Tap a name to mark it paid in full (one tap), mark a partial
amount (reply with a number), or view their recent ledger history to see
how the balance accumulated.

The existing `/mark_paid <name> [amount]` command form is untouched — this
panel only appears when /mark_paid is called with no arguments.

After a game is settled the panel is that game's one post: the sums on top
(head, from the closure row), who still owes FOR THAT GAME under them — what
is left from before is behind "Past dues": a button per game, each opening that
game's own dues, addresses and QR, and a way back (owner, 2026-12-30) — and two buttons for
everyone — "I've paid" and "What I owe". Nothing else is posted for a settle.

Callback data prefixes ({key} is the row's stable identity, see _row_key;
{tag} says what the message is, so a panel forgotten by a restart is rebuilt:
"h" the /dues message, a number the settled game on top ("12p": its past dues,
"12p7": game 7 opened from them, 0 what is owed for no game), "" neither):
  pay_pick:{idx}:{key}:{tag}  — select a player from the list
  pay_full:{idx}:{key}     — mark their full balance as paid
  pay_to:{idx}:{key}:{who}:{p|a} — paid to that collector (user id) or the
                             fund ("f"): just their part, or everything
  pay_all:{idx}:{key}      — this game and everything before it
  pay_past:{tag} / pay_now:{tag} — past dues / back to this game, for everyone
  pay_game:{game}:{old}    — one of the past games, for everyone
  pay_partial:{idx}:{key}  — prompt for a partial amount (reply)
  pay_extra:{idx}:{key}:{amount} — more than they owe, recorded on purpose
  pay_gave:{idx}:{key}     — someone in credit was paid back
  pay_history:{idx}:{key}  — show their recent ledger entries
  pay_back:{idx}:{key}:{tag} — history view -> back to player-action view
  pay_tolist:{tag}         — player-action view -> back to the list
  duespay:{paid|me|mine|qr|qrf}:{game id or 0} — for every member, see member_button

The index alone is not trusted: every refresh re-sorts session.balances, so
a button rendered before another admin's tap could point at a different
member by the time it is pressed. The key pins the member the button was
drawn for; the row is re-found by key (inside the write lock for payments).
"""
import asyncio
import json
import logging
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

import db
from bot_state import (
    bot, reply_error, safe_edit_text, send_md_fallback, markup_sig, kb_rows,
    _esc_md, _pending_payment_input, _prune_pending, _pending_live, is_chat_admin,
)
from rollcall_manager import manager
from services import dues as dues_svc
from services import my_dues as mine
import money as _money
from exceptions import duesTooMuch, insufficientPermissions, staleAmount

_MAX_SESSIONS = 64
_MAX_CREDIT_LINES = 8   # each says why: more would pass Telegram's message limit
_MAX_GAMES = 40    # past games with a button; the rest are in /dues and each person's own list
_MAX_LISTED = 20   # no pagination in this round — same scope boundary as the settle_dues picker


# ── Session state ─────────────────────────────────────────────────────────────

@dataclass
class _PaymentSession:
    chat_id: int
    balances: List[dict]  # [{"user_id":.., "member_name":.., "balance":..}, ...] index-stable
    more: int = 0                   # how many owe beyond the ones listed
    home: bool = False              # inside the /dues message: a way back
    game: Optional[int] = None      # the settled game whose post this is
    past: bool = False              # its past dues are on screen
    old: Optional[int] = None       # …or this one of the past games (0: owed for no game)
    open_games: List[dict] = field(default_factory=list)    # my_dues.by_game of what is on screen
    past_at: float = 0              # since when: the post is everyone's (close_past)
    before: tuple = (0, 0)          # (people, amount) owed from before that game
    anyone: bool = False            # somebody owes something, now or from before
    credit: List[dict] = field(default_factory=list)   # who the group owes
    drawn: Optional[tuple] = None   # (text, keyboard) of the list on screen; None = on a person
    cols: Optional[int] = None      # names a row, kept while the message lives
    person: Optional[tuple] = None  # (row key, text, button labels) while on one person's screen

_POST_KEY = "dues_post:"   # + chat id → "message:game", the live settled-game post
_FORGOTTEN = ("", "")      # drawn, for a post from before a restart: compare and redraw

# QR codes posted lately: (chat, game, address) → when.
_qr_sent: Dict[tuple, float] = {}
_QR_AGAIN = 3600        # by then the picture has scrolled away: offer it again


def _qr_posted(cid: int, game: int, upi: str) -> bool:
    """That game's QR for this address is still near the end of the chat."""
    at = _qr_sent.get((cid, game, upi))
    return at is not None and time.monotonic() - at < _QR_AGAIN


# (chat, person) → (amount, when): "I've paid" asks once before recording.
_confirming: Dict[tuple, tuple] = {}
_CONFIRM_S = 120

# keyed by (chat_id, message_id)
_sessions: Dict[tuple, _PaymentSession] = {}


# ── Panel builders ────────────────────────────────────────────────────────────

def _row_key(row: dict) -> str:
    """Short, stable identity for callback data (64-byte limit): u<uid> for a
    real user, n<crc32> of the lower-cased name for a proxy."""
    if row.get("user_id") is not None:
        return f"u{row['user_id']}"
    return "n%08x" % (zlib.crc32((row.get("member_name") or "").lower().encode()) & 0xFFFFFFFF)


def _tag(session: "_PaymentSession") -> str:
    if session.home or not session.game:
        return "h" if session.home else ""
    return f"{session.game}p{session.old}" if session.old is not None else f"{session.game}{'p' if session.past else ''}"


def _read_tag(tag: str) -> tuple:
    """(game, past, old) of a _tag."""
    game, p, old = tag.partition("p")
    if not game.isdigit():
        return None, False, None
    return int(game), bool(p) and not old, int(old) if old.isdigit() else None


def _shown_game(session: "_PaymentSession") -> Optional[int]:
    """The game whose dues are on screen."""
    return session.game if session.old is None else session.old


def _scope(session: "_PaymentSession") -> dict:
    """Which dues this list is about, as dues.mark_paid takes it: the settled
    game's, or (past) all but that game's; {} = everything."""
    if not session.game or (db.get_game_closure(session.game) or {}).get("chat_id") != session.chat_id:
        return {}
    return {"game": _shown_game(session), "past": session.past}


def _parts(session: "_PaymentSession", row: dict) -> list:
    """Who gets what of it: dues.by_receiver for what this list is about."""
    name = row["member_name"] if row["user_id"] is None else None
    scope = _scope(session)
    return dues_svc.by_receiver(dues_svc.payees_for(session.chat_id, row["user_id"], name, **scope) if scope
                                else dues_svc.payees(session.chat_id, row["user_id"], name))


def _game_line(cid: int, g: dict) -> str:
    """"Turf: ₹100 + ₹50 fine"."""
    sums = [_money.fmt(cid, g["share"])] if g["share"] else []
    if g["fines"]:
        sums.append(f"{_money.fmt(cid, g['fines'])} fine")
    return f"{_esc_md(g['label'])}: {' + '.join(sums)}"


def _head(session: "_PaymentSession") -> str:
    """The settled game's sums, above whatever the panel shows."""
    if not session.game:
        return ""
    if session.old == 0:
        return "📜 *Other dues*\nNot for one game: an old balance or a correction.\n\n"
    c = db.get_game_closure(_shown_game(session))
    if c is None or c.get("chat_id") != session.chat_id:
        return "↩️ This game's settlement was reversed.\n\n"
    return dues_svc.closed_text(session.chat_id, c) + "\n\n"


def _resolve_row(session: "_PaymentSession", idx: int, key: str):
    """The row the button was rendered for, or None if it left the list.
    Rows in credit follow the ones who owe, in one numbering."""
    rows = session.balances + session.credit
    if 0 <= idx < len(rows) and _row_key(rows[idx]) == key:
        return idx, rows[idx]
    for i, row in enumerate(rows):
        if _row_key(row) == key:
            return i, row
    return None


def _fmt_balance_label(chat_id: int, row: dict) -> str:
    return f"{row.get('label') or row['member_name']} — {_money.fmt(chat_id, row['balance'])}"[:64]


def _list_view(session: "_PaymentSession") -> Tuple[str, InlineKeyboardMarkup]:
    if _scope(session) and session.past:
        return _past_view(session)
    tag, head = _tag(session), _head(session)
    kb = InlineKeyboardMarkup(row_width=2)
    labels = [_fmt_balance_label(session.chat_id, row) for row in session.balances]
    # Two a row when they fit a phone: 18 rows of names filled the screen.
    # Decided once per message: a payment must not rearrange the list.
    if session.cols is None and labels:
        session.cols = 2 if all(len(x) <= 20 for x in labels) else 1
    cols = session.cols or 1
    buttons = [InlineKeyboardButton(x, callback_data=f"pay_pick:{i}:{_row_key(session.balances[i])}:{tag}")
               for i, x in enumerate(labels)]
    for i in range(0, len(buttons), cols):
        kb.row(*buttons[i:i + cols])
    # People in credit used to be left out here without a word, while the web
    # page showed them (owner, 2026-12-27).
    credit = "".join(f"\n🟢 {_esc_md(r.get('label') or r['member_name'])}: {_money.fmt(session.chat_id, -r['balance'])} "
                     f"in credit ({_esc_md(r['why'])})" for r in session.credit[:_MAX_CREDIT_LINES])
    if len(session.credit) > _MAX_CREDIT_LINES:
        credit += f"\n🟢 +{len(session.credit) - _MAX_CREDIT_LINES} more in credit: /dues → Money → All balances"
    scope = _scope(session)
    if session.home:
        for i, r in enumerate(session.credit[:_MAX_LISTED], len(session.balances)):
            kb.row(InlineKeyboardButton(f"🟢 {r.get('label') or r['member_name']} — in credit"[:64],
                                        callback_data=f"pay_pick:{i}:{_row_key(r)}:{tag}"))
    else:
        n, amount = session.before
        if scope and n and session.old is None:
            kb.row(InlineKeyboardButton(f"📜 Past dues: {n} {'person' if n == 1 else 'people'}, "
                                        f"{_money.fmt(session.chat_id, amount)}", callback_data=f"pay_past:{tag}"))
        if session.old is None:
            member_buttons(kb, session.chat_id, session.game, owed=session.anyone)
        else:
            if session.old and session.balances:
                member_buttons(kb, session.chat_id, session.old, one=True)
            kb.row(InlineKeyboardButton("⬅ Past dues", callback_data=f"pay_past:{session.game}"),
                   InlineKeyboardButton("🏠 Latest game", callback_data=f"pay_now:{session.game}"))
    if session.home:
        kb.row(InlineKeyboardButton("⬅ Dues", callback_data="dueshub:home"))
    if credit:
        credit = "\n" + credit + "\n_Credit comes off their next game by itself._"
    if not session.balances:
        done = ("✅ Nothing is left of these." if session.old == 0 else "✅ Everyone has paid for this game." if session.anyone or session.old is not None else
                "✅ No outstanding balances — everyone has paid.")
        return f"{head}{done}{credit}", kb
    more = (f"\n(+{session.more} more — /mark\\_paid <name>, or the full ledger in /dues)"
            if session.more else "")
    n = len(session.balances) + session.more
    title = (f"*Who still owes* — {n} {'person' if n == 1 else 'people'}{',' + _for_it(session) if session.old != 0 else ''}\n" + _sums(session) if scope else "*Who still owes*")
    return f"{head}💰 {title}\nAdmins and collectors: tap a name to mark it paid, guests too.{more}{credit}", kb


def _for_it(session: "_PaymentSession") -> str:
    return " in other dues" if session.old == 0 else " for this game"


def _sums(session: "_PaymentSession") -> str:
    """What the game's open dues are made of (owner, 2026-12-30: one total
    didn't say how much was fees and how much fines)."""
    cid, m, g = session.chat_id, _money.fmt, session.open_games[0]
    total = f"🧾 Total: *{m(cid, g['amount'])}*"
    if not g["rollcall_id"]:
        return total
    # The sum behind it, while nobody has paid; after that only what is left.
    how = (f"{m(cid, g['ground_cost'])} − {m(cid, g['subsidy'])} from {dues_svc.FUND} = "
           if g["subsidy"] and g["untouched"] else "")
    return f"🏟 Game fees: {how}{m(cid, g['share'])}\n⚠️ Penalties: {m(cid, g['fines'])}\n{total}"


def _past_view(session: "_PaymentSession") -> Tuple[str, InlineKeyboardMarkup]:
    """What is left from before the settled game: who owes for which game, and
    a button per game that opens it."""
    cid = session.chat_id
    kb = InlineKeyboardMarkup(row_width=1)
    back = InlineKeyboardButton("⬅ This game", callback_data=f"pay_now:{_tag(session)}")
    if not session.balances:
        kb.row(back)
        return "📜 *Past dues*\n✅ Nothing is left from before this game.", kb
    n, amount = session.before
    lines = [f"📜 *Past dues* — {n} {'person' if n == 1 else 'people'}, {_money.fmt(cid, amount)} from before this game"]
    for g in session.open_games[:_MAX_GAMES]:
        # The amount first: a long title is what a phone cuts off.
        kb.row(InlineKeyboardButton(f"{_money.fmt(cid, g['amount'])} · {g['on']}"[:64],
                                    callback_data=f"pay_game:{session.game}:{g['rollcall_id']}"))
    kb.row(back)
    shown = 0
    for g in session.open_games:
        who = ", ".join(f"{_esc_md(p['name'])} {_money.fmt(cid, p['amount'])}" for p in g["people"])
        line = f"• *{_esc_md(g['on'])}*: {who}"
        if sum(map(len, lines)) + len(line) > 2800:
            lines.append(f"(+{len(session.open_games) - shown} older games)")
            break
        lines.append(line)
        shown += 1
    lines.append("Tap a game to see who owes, where to pay and its QR code.")
    return "\n".join(lines), kb


def member_buttons(kb, chat_id: int, game: Optional[int] = None, owed: bool = True, one: bool = False) -> None:
    """The buttons any member may tap, on a settled game's post and on the
    reminder. Answers are pop-ups for the person who tapped, never messages.
    one: a past game opened from the post, "What I owe" is about that game."""
    game = game or 0
    if owed:
        row = []
        if mine.may_record(chat_id):
            row.append(InlineKeyboardButton("✅ I've paid", callback_data=f"duespay:paid:{game}"))
        kb.row(*row, InlineKeyboardButton("💳 What I owe", callback_data=f"duespay:{'mine' if one else 'me'}:{game}"))
        from handlers.my_dues import private_link
        link = private_link()
        if link and not one:
            kb.row(InlineKeyboardButton("💬 My dues, game by game", url=link))
    if game and owed and _money.upi_ok(chat_id):
        c = db.get_game_closure(game)
        to = dues_svc.game_addresses(chat_id, c) if c else {}
        # The addresses are written in the post; a picture of each on request.
        two = to.get("fund") and to["fund"] != to.get("game")
        row = []
        if to.get("game") and not _qr_posted(chat_id, game, to["game"]):
            row.append(InlineKeyboardButton("📱 Game QR" if two else "📱 Show QR code", callback_data=f"duespay:qr:{game}"))
        if two and not _qr_posted(chat_id, game, to["fund"]):
            row.append(InlineKeyboardButton("📱 Fines QR", callback_data=f"duespay:qrf:{game}"))
        if row:
            kb.row(*row)


def _credit_view(session: "_PaymentSession", idx: int, row: dict) -> Tuple[str, InlineKeyboardMarkup]:
    cid, key = session.chat_id, _row_key(row)
    text = (f"🟢 *{_esc_md(row.get('label') or row['member_name'])}* is {_money.fmt(cid, -row['balance'])} in credit"
            f"\nWhy: {_esc_md(row['why'])}.\nIt comes off their next game by itself. Tap below only if you gave it back.")
    kb = InlineKeyboardMarkup(row_width=2)
    kb.row(InlineKeyboardButton(f"💸 Paid back {_money.fmt(cid, -row['balance'])}", callback_data=f"pay_gave:{idx}:{key}"))
    kb.row(InlineKeyboardButton("📜 History", callback_data=f"pay_history:{idx}:{key}"),
           InlineKeyboardButton("⬅ Back", callback_data=f"pay_tolist:{_tag(session)}"))
    return text, kb


def _player_action_view(session: "_PaymentSession", idx: int) -> Tuple[str, InlineKeyboardMarkup]:
    row = (session.balances + session.credit)[idx]
    if row["balance"] < 0:
        return _credit_view(session, idx, row)
    key = _row_key(row)
    scope = _scope(session)
    text = (f"{'' if session.past else _head(session)}💰 *{_esc_md(row.get('label') or row['member_name'])}* owes "
            f"{_money.fmt(session.chat_id, row['balance'])}"
            + (" from before this game" if scope and session.past else _for_it(session) if scope else ""))
    kb = InlineKeyboardMarkup(row_width=2)
    cid = session.chat_id
    owed = _parts(session, row)
    collectors = [p for p in owed if p["receiver_uid"] is not None]
    # Game by game: the lines add up to the amount above them.
    games = row["games"]
    if len(games) > 1 or games and games[0]["share"] and games[0]["fines"] or session.past:
        text += "".join(f"\n• {_game_line(cid, g)}" for g in games[:12])
        if len(games) > 12:
            text += f"\n• {len(games) - 12} older games: {_money.fmt(cid, sum(g['amount'] for g in games[12:]))}"
    # Who got the money: it comes off what the group owes that collector.
    # Only the fund left: nothing to choose, but it is said (owner, 2026-12-31).
    text += ("\nWho received it?" if collectors
             else (("\n✅ Ground fee is clear." if all(not g["share"] for g in games) else "")
                   + f"\nThis goes to *{dues_svc.FUND}*:"))
    if collectors:
        full = _money.fmt(cid, row["balance"])

        def to(label, who, how):
            return InlineKeyboardButton(label[:64], callback_data=f"pay_to:{idx}:{key}:{who}:{how}")
        if len(owed) > 1:
            kb.add(InlineKeyboardButton(f"✅ {full}: each their part", callback_data=f"pay_full:{idx}:{key}"))
            for p in owed:
                kb.add(to(f"✅ {_money.fmt(cid, p['amount'])} → {p['receiver_name'] or dues_svc.FUND}",
                          p["receiver_uid"] or "f", "p"))
        for p in collectors:
            kb.add(to(f"{'All ' if len(owed) > 1 else '✅ '}{full} → {p['receiver_name']}", p["receiver_uid"], "a"))
        kb.add(to(f"🏦 {'All ' if len(owed) > 1 else ''}{full} → {dues_svc.FUND}", "f", "a"))
        kb.add(InlineKeyboardButton("✏️ Another amount", callback_data=f"pay_partial:{idx}:{key}"))
    else:
        kb.row(InlineKeyboardButton(f"🏦 {_money.fmt(cid, row['balance'])} → {dues_svc.FUND}",
                                    callback_data=f"pay_full:{idx}:{key}"))
        kb.row(InlineKeyboardButton("✏️ Another amount", callback_data=f"pay_partial:{idx}:{key}"))
    if row["total"] > row["balance"]:
        kb.row(InlineKeyboardButton(f"✅ All dues, {'this game too' if session.past else 'past too'}: "
                                    f"{_money.fmt(cid, row['total'])}", callback_data=f"pay_all:{idx}:{key}"))
    kb.row(
        InlineKeyboardButton("📜 History", callback_data=f"pay_history:{idx}:{key}"),
        InlineKeyboardButton("⬅ Back", callback_data=f"pay_tolist:{_tag(session)}"),
    )
    return text, kb


def _history_view(session: "_PaymentSession", idx: int) -> Tuple[str, InlineKeyboardMarkup]:
    row = (session.balances + session.credit)[idx]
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
        lines.append(f"  {sign}{_money.fmt(session.chat_id, e['amount'])} {_esc_md(dues_svc.entry_text(e, session.chat_id))} [{ts}]")
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(InlineKeyboardButton("⬅ Back", callback_data=f"pay_back:{idx}:{_row_key(row)}:{_tag(session)}"))
    return ("" if session.past else _head(session)) + "\n".join(lines), kb


# ── Public API ────────────────────────────────────────────────────────────────

async def send_payment_panel(chat_id: int, mid: Optional[int] = None, game: Optional[int] = None) -> None:
    """Send the payment-marking panel — bare /mark_paid, and right after a
    game is settled ("who still owes"). Updates in place as people are marked
    paid. mid — draw it in that message (the /dues one). game — the game just
    settled: its sums are the top of the message."""
    session = _PaymentSession(chat_id=chat_id, balances=[], home=mid is not None, game=game)
    text, kb = _list_now(session)
    session.drawn = (text, markup_sig(kb))
    from handlers.dues_hub import release
    release(chat_id, mid)
    if mid is not None:
        _sessions[(chat_id, mid)] = session
    if mid is None or not await safe_edit_text(chat_id, mid, text, reply_markup=kb, parse_mode="Markdown"):
        _sessions.pop((chat_id, mid), None)
        sent = await send_md_fallback(chat_id, text, reply_markup=kb)      # the record of a settlement: never lost
        _sessions[(chat_id, sent.message_id)] = session
        if game:
            db.set_system_config(f"{_POST_KEY}{chat_id}", f"{sent.message_id}:{game}")
            await _retire_older(chat_id, sent.message_id)
    while len(_sessions) > _MAX_SESSIONS:
        _sessions.pop(next(iter(_sessions)))


def restore_posts() -> None:
    """After a restart: each group's settled-game post is live again. It was
    known in memory only, so a payment marked on the web left it showing old
    dues until someone tapped it (owner, 2026-12-27). The next live_sync pass
    redraws it, silently, if anything changed."""
    for key, value in db.get_system_configs(_POST_KEY).items():
        try:
            cid = int(key[len(_POST_KEY):])
            mid, game = (int(x) for x in value.split(":"))
        except ValueError:
            continue
        if (cid, mid) not in _sessions and db.get_or_create_chat(cid).get("dues_enabled"):
            _sessions[(cid, mid)] = _PaymentSession(chat_id=cid, balances=[], game=game, drawn=_FORGOTTEN)


async def _redraw_post(cid: int, mid: int, session: "_PaymentSession", text: str, kb) -> None:
    """Edit a live list; a settled game's post that was deleted is posted
    again, so the group is never left without the latest dues."""
    was, session.drawn = session.drawn, (text, markup_sig(kb))
    try:
        await bot.edit_message_text(text, cid, mid, reply_markup=kb, parse_mode="Markdown")
    except Exception as e:
        why = str(e).lower()
        if "not modified" in why:
            return
        if "message to edit not found" not in why and "message_id_invalid" not in why:
            logging.warning("dues list not redrawn (chat=%s msg=%s): %s", cid, mid, e)
            return
        _sessions.pop((cid, mid), None)
        if session.game and was != _FORGOTTEN and not manager.get_shh_mode(cid):
            await send_payment_panel(cid, game=session.game)
        elif session.game:
            db.set_system_config(f"{_POST_KEY}{cid}", "")


async def _retire_older(chat_id: int, newest: int) -> None:
    """One live list per chat: earlier games' posts keep their sums and drop
    the list, or every payment would edit each of them."""
    for (c, mid), session in list(_sessions.items()):
        if c == chat_id and mid != newest and session.game:
            _sessions.pop((c, mid), None)
            session.old = None
            await safe_edit_text(c, mid, _head(session).strip(), reply_markup=InlineKeyboardMarkup(),
                                 parse_mode="Markdown")


def _rebuild(call) -> Optional["_PaymentSession"]:
    """A panel this process doesn't know (a restart, a deploy): what it was is
    in its buttons, everything it shows is in the ledger."""
    datas = [b.callback_data or "" for row in kb_rows(getattr(call.message, "reply_markup", None)) for b in row]
    tag = next((d.rsplit(":", 1)[1] for d in datas
                if d.startswith(("pay_tolist:", "pay_back:", "pay_past:", "pay_now:")) or d.startswith("pay_pick:") and d.count(":") == 3), None)
    if tag is None:
        return None
    cid = call.message.chat.id
    game, past, old = _read_tag(tag)
    if game and (db.get_game_closure(game) or {}).get("chat_id") != cid:
        game, past, old = None, False, None
    session = _PaymentSession(chat_id=cid, balances=[], home=tag == "h", game=game, past=past, old=old)
    _list_now(session)
    _sessions[(cid, call.message.message_id)] = session
    while len(_sessions) > _MAX_SESSIONS:
        _sessions.pop(next(iter(_sessions)))
    return session


# One "Payments" message per chat, added to as people pay — a message each
# buried the chat after a game (owner, 2026-12-27). Every payment is still in
# the group's history, which is what the ledger could be rebuilt from.
# chat id → {mid, lines, total, at}. Also in system_config, so a deploy doesn't
# start a second message (owner, 2026-12-29).
_receipts: Dict[int, dict] = {}
_RECEIPT_KEY = "dues_receipt:"
_receipt_locks: Dict[int, asyncio.Lock] = {}
_RECEIPT_WINDOW_S = 12 * 3600
_RECEIPT_MAX_CHARS = 3500


def _receipt_book(cid: int) -> Optional[dict]:
    if cid not in _receipts:
        try:
            book = json.loads(db.get_system_config(f"{_RECEIPT_KEY}{cid}") or "null")
            if book and {"mid", "lines", "total", "at"} <= set(book):
                _receipts[cid] = book
        except (ValueError, TypeError):
            logging.warning("payments message of chat %s not readable, starting a new one", cid)
    return _receipts.get(cid)


def _keep_receipt(cid: int, book: dict) -> None:
    _receipts[cid] = book
    db.set_system_config(f"{_RECEIPT_KEY}{cid}", json.dumps(book, ensure_ascii=False))


async def post_payment(cid: int, result: dict, tell: bool = True) -> bool:
    """Post one recorded payment in the group, and tell the player in their
    private chat with the bot (tell=False: they are looking at it there)."""
    added = await _post_receipt(cid, result)
    if tell:
        from handlers.my_dues import tell_payer
        await tell_payer(cid, result)
    return added


async def _post_receipt(cid: int, result: dict) -> bool:
    """Put one recorded payment (mark_paid / self_paid result) in the chat,
    without a notification. True when it was added to a message already
    there — a typed command then still needs its own sign that it worked."""
    line = result.get("receipt") or result["announcement"]
    async with _receipt_locks.setdefault(cid, asyncio.Lock()):
        now = datetime.now().timestamp()
        book = _receipt_book(cid)
        if book and now - book["at"] < _RECEIPT_WINDOW_S:
            lines = book["lines"] + line.split("\n")
            total = book["total"] + (result.get("amount") or 0)
            text = f"💰 *Payments* — {len(lines)}, {_money.fmt(cid, total)} in all\n" + "\n".join(lines)
            if len(text) <= _RECEIPT_MAX_CHARS and await safe_edit_text(
                    cid, book["mid"], text, parse_mode="Markdown"):
                _keep_receipt(cid, {**book, "lines": lines, "total": total})
                return True
        # First one, a full or old message, or it can't be edited (deleted).
        _receipts.pop(cid, None)
        try:
            sent = await send_md_fallback(cid, f"💰 *Payments*\n{line}", disable_notification=True)
        except Exception:
            # The payment is saved. Raising told the admin "Error, try
            # /mark_paid manually" — and the same money was recorded twice.
            logging.exception("payment saved, not posted (chat=%s): %s", cid, line)
            return False
        _keep_receipt(cid, {"mid": sent.message_id, "lines": line.split("\n"),
                            "total": result.get("amount") or 0, "at": now})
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
    owed, rows = mine.who_owes(session.chat_id)
    session.credit = dues_svc.credits(session.chat_id, rows)
    session.anyone, scope = bool(owed), _scope(session)
    if not scope:
        session.past, session.old = False, None
    here = _shown_game(session)
    for b in owed:
        # On a game's post only that game, or only what is left from before it.
        games = b["games"]
        b["before"] = b["total"] - sum(g["amount"] for g in games if g["rollcall_id"] == session.game)
        if scope:
            games = [g for g in games if ((g["rollcall_id"] or 0) == here) != session.past]
            b["balance"] = sum(g["amount"] for g in games)
        b["games"] = games
    if scope:
        past = [b["before"] for b in owed if b["before"] > 0]
        session.before = (len(past), sum(past))
        owed = sorted((b for b in owed if b["balance"] > 0), key=lambda b: -b["balance"])
        if not session.past:
            played = {dues_svc.ledger_key(session.chat_id, u["user_id"] if u.get("proxy_name") is None else None,
                                          u.get("proxy_name") or "") for u in db.get_rollcall_in_users(here)}
            session.credit = [c for c in session.credit
                              if dues_svc.ledger_key(session.chat_id, c["user_id"], c["member_name"]) in played]
    session.open_games = mine.by_game(session.chat_id, owed) if scope else []
    session.balances, session.more = owed[:_MAX_LISTED], max(0, len(owed) - _MAX_LISTED)
    return _list_view(session)


async def _show_person(cid: int, mid: int, session: "_PaymentSession", idx: int) -> None:
    text, kb = _player_action_view(session, idx)
    session.drawn = None
    session.person = (_row_key((session.balances + session.credit)[idx]), text, _labels(kb))
    await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")


def _labels(kb) -> Optional[list]:
    """The words on a message's buttons; None when Telegram didn't send them."""
    return [str(b.text) for row in kb_rows(kb) for b in row] or None


async def _refresh_list(cid: int, mid: int, session: "_PaymentSession") -> None:
    text, kb = _list_now(session)
    session.drawn, session.person = (text, markup_sig(kb)), None
    await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")


_PAST_S = 180


async def close_past(cid: int) -> None:
    """The post is one message for the whole group: past dues somebody opened
    go back to the game by themselves (not while a person is open)."""
    now = datetime.now().timestamp()
    for (c, mid), session in list(_sessions.items()):
        if c == cid and (session.past or session.old is not None) and session.drawn is not None \
                and now - session.past_at > _PAST_S:
            session.past, session.old, session.cols = False, None, None
            await _refresh_list(cid, mid, session)


async def sync_panels(cid: int) -> None:
    """Bring this chat's "Who still owes" lists up to date with the ledger —
    a payment marked on the web, by /mark_paid or on another of these
    panels. The list, or the one person it is open on (not a history or a
    question), and only when what it shows changed."""
    for (c, mid), session in list(_sessions.items()):
        if c != cid:
            continue
        if session.drawn is None:
            if session.person is None:
                continue
            _list_now(session)
            found = _resolve_row(session, 0, session.person[0])
            if found is None:                      # paid meanwhile
                await _refresh_list(cid, mid, session)
            else:
                text, kb = _player_action_view(session, found[0])
                if (text, _labels(kb)) != session.person[1:]:      # not a row that only moved
                    await _show_person(cid, mid, session, found[0])
            continue
        # Don't re-sort the list under a tap in flight: a person picked from
        # it is re-found by key (_resolve_row), so a redraw is safe anyway.
        balances_before = session.balances, session.credit
        text, kb = _list_now(session)
        if (text, markup_sig(kb)) == session.drawn:
            session.balances, session.credit = balances_before
            continue
        await _redraw_post(cid, mid, session, text, kb)


# ── Callback handler ──────────────────────────────────────────────────────────

@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("pay_"))
async def payment_panel_callback(call):
    try:
        cid  = call.message.chat.id
        mid  = call.message.message_id
        data = call.data

        if data.startswith(("pay_past:", "pay_now:", "pay_game:")):
            # To read, for everyone: nothing is recorded.
            session = _sessions.get((cid, mid)) or _rebuild(call)
            if session is None or not db.get_or_create_chat(cid).get("dues_enabled"):
                await bot.answer_callback_query(call.id, "This is out of date. /my_dues shows what you owe.")
                return
            old = data.rsplit(":", 1)[1] if data.startswith("pay_game:") else ""
            if old and old != "0" and (db.get_rollcall_in_chat(int(old), cid) if old.isdigit() else None) is None:
                await bot.answer_callback_query(call.id, "That game isn't in this group.", show_alert=True)
                return
            _forget_question(cid, mid)
            session.past, session.old = data.startswith("pay_past:"), int(old) if old else None
            session.past_at = datetime.now().timestamp()
            session.cols = None
            await bot.answer_callback_query(call.id)
            await _refresh_list(cid, mid, session)
            return

        role = await _payment_role(call)
        if role is None:
            return

        session = _sessions.get((cid, mid))
        rebuilt = False
        if session is None and db.get_or_create_chat(cid).get("dues_enabled"):
            session = _rebuild(call)
            rebuilt = session is not None
        if session is None:
            await bot.answer_callback_query(call.id, "Panel expired — run /mark_paid again.")
            return
        session.past_at = datetime.now().timestamp()    # in use: past dues stay open (close_past)

        if not data.startswith("pay_partial:"):
            _forget_question(cid, mid)      # any other tap: no amount is awaited here
        if data.split(":")[0] == "pay_tolist":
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
        idx, row = found
        if data.startswith(("pay_pick:", "pay_back:", "pay_full:", "pay_all:", "pay_to:", "pay_gave:")):
            was = row["balance"]
            _list_now(session)                      # today's amounts, whatever was on screen
            found = _resolve_row(session, idx, key)
            if found is None:
                await _refresh_list(cid, mid, session)
                await bot.answer_callback_query(call.id, "They're settled now — nothing recorded.", show_alert=True)
                return
            idx, row = found

        if data.startswith(("pay_full:", "pay_all:", "pay_to:", "pay_gave:")):
            # The buttons say an amount: record only if that is still the
            # amount. What Telegram says was on screen decides, so a restart
            # alone refuses nothing (owner, 2026-12-27).
            shown = _labels(getattr(call.message, "reply_markup", None))
            now = _labels(_player_action_view(session, idx)[1])
            if shown != now if shown is not None else rebuilt or was != row["balance"]:
                await _show_person(cid, mid, session, idx)
                bal = row["balance"]
                await bot.answer_callback_query(
                    call.id, f"Not recorded: the amounts changed after this was opened. {row['member_name'][:60]} "
                             + (f"now owes {_money.fmt(cid, bal)}." if bal > 0 else f"is {_money.fmt(cid, -bal)} in credit.")
                             + " Tap again if that's right.", show_alert=True)
                return

        if data.startswith("pay_pick:"):
            await _show_person(cid, mid, session, idx)
            await bot.answer_callback_query(call.id)

        elif data.startswith(("pay_full:", "pay_all:", "pay_to:")):
            receiver = how = None
            if data.startswith("pay_to:"):
                try:
                    receiver, how = ("fund" if parts[3] == "f" else parts[3] if parts[3][:1] == "x"
                                      else int(parts[3])), parts[4]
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
                    owed = _parts(session, row)
                    part = next((p for p in owed if (p["receiver_uid"] or "fund") == receiver), None)
                    if how == "p" and part is None:
                        await bot.answer_callback_query(call.id, "That entry is stale — go back to the list.")
                        return
                    amount = part["amount"] if how == "p" else None
                if row["balance"] <= 0:
                    await bot.answer_callback_query(call.id, "They don't owe anything now.")
                    return
                result = dues_svc.mark_paid(
                    cid, row["member_name"], actor.id, actor_name,
                    receiver=receiver, amount=amount, is_admin=role == "admin", known_identity=known,
                    **({} if data.startswith("pay_all:") else _scope(session)),
                )
            await post_payment(cid, result)
            await _refresh_list(cid, mid, session)
            await bot.answer_callback_query(call.id, "✅ Marked paid")

        elif data.startswith("pay_partial:"):
            session.drawn = session.person = None   # a question: live_sync leaves it alone
            row = (session.balances + session.credit)[idx]
            _prune_pending(_pending_payment_input)
            _pending_payment_input[(cid, call.from_user.id)] = {
                "member_name": row["member_name"], "user_id": row["user_id"], "mid": mid,
                "is_admin": role == "admin", "scope": _scope(session), "_ts": datetime.now().timestamp(),
            }
            await bot.answer_callback_query(call.id)
            kb = InlineKeyboardMarkup()
            kb.row(InlineKeyboardButton("⬅ Back", callback_data=f"pay_back:{idx}:{key}:{_tag(session)}"))
            await safe_edit_text(
                cid, mid,
                f"✏️ Reply with the amount ({_money.symbol(session.chat_id).strip()}) *{_esc_md(row['member_name'])}* "
                f"paid. They owe {_money.fmt(cid, row['balance'])}"
                + (f"{' from before this game' if session.past else _for_it(session)}, {_money.fmt(cid, row['total'])} in all."
                   if row.get("total", 0) > row["balance"] else ".")
                + "\nIt goes to " + ", then ".join(f"{_esc_md(p['receiver_name'] or dues_svc.FUND)} "
                                                   f"({_money.fmt(cid, p['amount'])})" for p in _parts(session, row)) + ".",
                reply_markup=kb, parse_mode="Markdown",
            )

        elif data.startswith(("pay_extra:", "pay_gave:")):
            actor = call.from_user
            actor_name = actor.first_name or actor.username or "Admin"
            if role != "admin" and data.startswith("pay_gave:"):
                await bot.answer_callback_query(call.id, "⛔ Only admins can pay a credit back", show_alert=True)
                return
            async with manager.get_chat_write_lock(cid):
                _list_now(session)
                found = _resolve_row(session, idx, key)
                row = found and found[1]
                if data.startswith("pay_gave:"):
                    if row is None or row["balance"] >= 0:
                        await bot.answer_callback_query(call.id, "They aren't in credit any more.")
                        return
                    result = dues_svc.pay_back(cid, row["member_name"], actor.id, actor_name,
                                               known_identity=row["user_id"] if row["user_id"] is not None else row["member_name"])
                else:
                    from handlers.dues import _read_btn_amount
                    if row is None or row["balance"] <= 0:       # paid meanwhile: this would be the double entry
                        await bot.answer_callback_query(call.id, "They don't owe anything now — nothing recorded.",
                                                        show_alert=True)
                        return
                    result = dues_svc.mark_paid(
                        cid, row["member_name"], actor.id, actor_name, amount=_read_btn_amount(cid, parts[3]),
                        is_admin=role == "admin", allow_extra=True, **_scope(session),
                        known_identity=row["user_id"] if row["user_id"] is not None else row["member_name"])
            await post_payment(cid, result)
            await _refresh_list(cid, mid, session)
            await bot.answer_callback_query(call.id, "✅ Recorded")

        elif data.startswith("pay_history:"):
            session.drawn = session.person = None   # history: live_sync leaves it alone
            text, kb = _history_view(session, idx)
            await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")
            await bot.answer_callback_query(call.id)

        elif data.startswith("pay_back:"):
            await _show_person(cid, mid, session, idx)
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


def _forget_question(cid: int, mid: int) -> None:
    for k in [k for k, v in _pending_payment_input.items() if k[0] == cid and v.get("mid") == mid]:
        _pending_payment_input.pop(k, None)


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
        pending = _pending_payment_input.get((cid, uid))
        if not pending:
            return
        amount = _money.parse(cid, message.text.strip())
        actor_name = message.from_user.first_name or message.from_user.username or "Admin"
        pending_uid = pending.get("user_id")
        known = pending_uid if pending_uid is not None else pending["member_name"]

        mid = pending.get("mid")
        session = _sessions.get((cid, mid)) if mid is not None else None
        try:
            async with manager.get_chat_write_lock(cid):
                result = dues_svc.mark_paid(
                    cid, pending["member_name"], uid, actor_name,
                    amount=amount, is_admin=bool(pending.get("is_admin")), known_identity=known,
                    **(pending.get("scope") or {}),
                )
        except duesTooMuch as exc:
            # Nothing recorded. A typo: reply again. Really paid ahead: one tap.
            if session is None or exc.owed <= 0:
                raise
            from handlers.dues import _btn_amount
            key = _row_key({"user_id": pending_uid, "member_name": pending["member_name"]})
            kb = InlineKeyboardMarkup()
            kb.row(InlineKeyboardButton(f"Record {_money.fmt(cid, amount)} anyway",
                                        callback_data=f"pay_extra:0:{key}:{_btn_amount(cid, amount)}"))
            kb.row(InlineKeyboardButton("⬅ Back", callback_data=f"pay_tolist:{_tag(session)}"))
            await safe_edit_text(
                cid, mid, f"⚠️ {_esc_md(str(exc))}\nReply with the right amount, or record it anyway: "
                          f"{_money.fmt(cid, amount - exc.owed)} is kept for their next game.",
                reply_markup=kb, parse_mode="Markdown")
            return
        _pending_payment_input.pop((cid, uid), None)
        await post_payment(cid, result)
        if session is not None:
            await _refresh_list(cid, mid, session)
    except Exception as e:
        await reply_error(message, e)


# ── For every member: "I've paid", "What I owe" ───────────────────────────────

def _my_part(cid: int, uid: int, balance: int, game: int = 0, this: int = 0, most: int = 200) -> str:
    """What one person owes and where, for a pop-up (200 characters at most).
    game, this: only that game's part, and how much it is. What doesn't fit is
    left out by whole lines: half a UPI id is somebody else's."""
    lines = [f"You owe {_money.fmt(cid, this)} for this game" if game else f"You owe {_money.fmt(cid, balance)}"]
    for p in dues_svc.payees_for(cid, uid, None, game) if game else dues_svc.payees(cid, uid):
        lines.append(f"{_money.fmt(cid, p['amount'])} → {p['to']}"
                     + (f": {p['upi']}" if p["upi"] else ""))
    more = "\n… the rest: /my_dues"
    if len("\n".join(lines)) > most:
        while len(lines) > 1 and len("\n".join(lines) + more) > most:
            lines.pop()
        return "\n".join(lines) + more
    return "\n".join(lines)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("duespay:"))
async def member_button(call):
    """Buttons under a settled game and the weekly reminder. They only ever
    touch the balance of whoever taps, and answer in a pop-up."""
    try:
        cid, uid = call.message.chat.id, call.from_user.id
        _, what, game = call.data.split(":")
        if not db.get_or_create_chat(cid).get("dues_enabled"):
            await bot.answer_callback_query(call.id, "Dues is off for this group now.", show_alert=True)
            return
        if what in ("qr", "qrf"):
            await _show_qr(call, cid, int(game), "fund" if what == "qrf" else "game")
            return
        balance = db.get_dues_balance(cid, user_id=uid)
        if what == "mine" and balance > 0:
            this = sum(p["amount"] for p in dues_svc.payees_for(cid, uid, None, int(game)))
            await bot.answer_callback_query(
                call.id, (_my_part(cid, uid, balance, int(game), this) if this else "✅ You owe nothing for this game.\n"
                          f"In all you owe {_money.fmt(cid, balance)}.")[:200], show_alert=True)
            return
        if balance <= 0:
            await bot.answer_callback_query(
                call.id, "✅ You don't owe anything." + (f" You're {_money.fmt(cid, -balance)} in credit."
                                                        if balance < 0 else ""), show_alert=True)
            return
        if what == "me":
            await bot.answer_callback_query(call.id, _my_part(cid, uid, balance), show_alert=True)
            return
        if what != "paid":
            await bot.answer_callback_query(call.id)
            return
        if not mine.may_record(cid):
            await bot.answer_callback_query(call.id, "An admin records payments here. Ask one to mark you paid.",
                                            show_alert=True)
            return
        now = datetime.now().timestamp()
        # Under a settled game: that game first, then what is left from before.
        rc = int(game)
        this = sum(p["amount"] for p in dues_svc.payees_for(cid, uid, None, rc)) if rc else 0
        rc, paying = (rc, this) if this else (0, balance)
        asked, at = _confirming.pop((cid, uid), (None, 0))
        if asked != (rc, paying) or now - at > _CONFIRM_S:
            # A button everyone sees is easy to hit by mistake: ask once.
            _confirming[(cid, uid)] = ((rc, paying), now)
            while len(_confirming) > 500:
                _confirming.pop(next(iter(_confirming)))
            ask = ((f"\nPast dues: {_money.fmt(cid, balance - paying)}" if balance > paying else "")
                   + "\n\nPaid it? Tap “I've paid” once more.")
            await bot.answer_callback_query(
                call.id, _my_part(cid, uid, balance, rc, paying, 200 - len(ask)) + ask, show_alert=True)
            return
        name = call.from_user.first_name or call.from_user.username or "Member"
        try:
            async with manager.get_chat_write_lock(cid):
                result = mine.record(cid, uid, name, "Telegram", rc or None, shown=paying)
        except (staleAmount, insufficientPermissions) as exc:   # e.g. an admin marked it meanwhile
            await bot.answer_callback_query(call.id, str(exc)[:200], show_alert=True)
            return
        await bot.answer_callback_query(call.id, f"✅ {_money.fmt(cid, result['amount'])} recorded. Thanks!")
        await post_payment(cid, result)
        await sync_panels(cid)
    except Exception as exc:
        logging.exception("member_button error")
        await reply_error(call.message, exc)


async def _show_qr(call, cid: int, game: int, which: str = "game") -> None:
    c = db.get_game_closure(game)
    if c is None or c.get("chat_id") != cid:
        await bot.answer_callback_query(call.id, "That game isn't settled any more.", show_alert=True)
        return
    upi = dues_svc.game_addresses(cid, c)[which]
    if not upi:
        await bot.answer_callback_query(call.id, "No UPI id is saved for that.", show_alert=True)
        return
    if _qr_posted(cid, game, upi):
        await bot.answer_callback_query(call.id, "The QR code is already posted below.", show_alert=True)
        return
    _qr_sent[(cid, game, upi)] = time.monotonic()
    while len(_qr_sent) > 500:
        _qr_sent.pop(next(iter(_qr_sent)))
    await bot.answer_callback_query(call.id)
    from handlers.dues import _send_close_qr
    # Fines differ from person to person: that QR leaves the amount to the payer.
    await _send_close_qr(cid, upi, c["per_head"] if which == "game" else None,
                         dues_svc.game_on(cid, c.get("title"), game))
    await sync_panels(cid)      # its button has done its job
