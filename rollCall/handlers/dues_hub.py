"""/dues — one message for everything about dues.

Every screen is a view: `_VIEWS[name](cid, arg)` returns (text, keyboard) from
the data as it stands, and `show` draws it in the message the button was tapped
on. So a tap never adds a message to the chat, and live_sync can redraw any
view that no longer matches the data (`sync_views`). What the group must know —
a settled game, a penalty, a reminder — is posted by the handler that did it.

  home      what needs doing: games to settle, who owes
  pick      which game to settle
  (penalties: handlers/penalty_panel, drawn in the same message)
  card      the game's cost, split, collector and where the money goes → Settle
  played    who came along without voting (handlers/players)
  collector / subsidy   choices made from the card
  done      settled
  money, ledger, fund, games, game, undo
  settings, pen, remind

Buttons: dueshub:<view>[:<arg>]; `dueshub:set:<key>:<0|1>` flips a setting,
`dueshub:upi:<group|fund>` asks for an address. Ids in them are checked against
the chat — callback data can be made up.
"""
import logging
from datetime import datetime

from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

import db
import money as _money
from bot_state import (
    bot, reply_error, safe_edit_text, send_md_fallback, _esc_md, is_chat_admin,
    markup_sig, namesake_labels, _pending_subsidy_input, _prune_pending,
)
from exceptions import duesGameAlreadyClosed, duesNothingToClose, incorrectParameter
from services import dues as dues_svc

_MAX_VIEWS = 64
_MAX_DRAFTS = 200
_LEDGER_PAGE = 30
_FUND_PAGE = 10

# (chat id, message id) → {view, arg, drawn}; drawn None = being answered
# (a prompt), left alone by live_sync. In memory: after a restart a button
# still works, the message just isn't redrawn by itself until it is tapped.
_views: dict[tuple, dict] = {}
# (chat id, rollcall id) → what the fund pays, chosen on the card but not
# settled yet. The Settle button carries it, so what was shown is charged.
_drafts: dict[tuple, int] = {}


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text[:64], callback_data=data)


def _name_rows(kb, buttons: list, labels: list) -> None:
    from handlers.penalty_panel import name_columns
    cols = name_columns(labels)
    for i in range(0, len(buttons), cols):
        kb.row(*buttons[i:i + cols])


def _home_row(kb, back: tuple | None = None) -> None:
    kb.row(*([_btn(*back)] if back else []), _btn("⬅ Dues", "dueshub:home"))


def _pager(kb, view: str, page: int, pages: int) -> None:
    nav = []
    if page > 0:
        nav.append(_btn("⬅ Newer" if view == "fund" else "⬅", f"dueshub:{view}:{page - 1}"))
    if page < pages - 1:
        nav.append(_btn("Older ➡" if view == "fund" else "➡", f"dueshub:{view}:{page + 1}"))
    if nav:
        kb.row(*nav)


def _s(n: int) -> str:
    return "" if n == 1 else "s"


# ── Where the money goes ─────────────────────────────────────────────────────

def money_lines(cid: int, pay_to: dict, collector: str | None = None) -> list[str]:
    """Two short lines at most: the ground share to the collector, fines to
    the fund — or one, when it is all the same address."""
    game, fund = pay_to["game"], pay_to["fund"]
    if not game and not fund:
        return ["⚠️ No payment address yet — add one in ⚙️ Settings"]
    if game == fund and not pay_to["own"]:
        who = f" (collected by {_esc_md(collector)})" if collector else ""
        return [f"💳 Ground share and fines → `{game}`{who}"]
    who = f"{_esc_md(collector)} · " if collector and pay_to["own"] else ""
    return [f"🏟 Ground share → {who}`{game}`" if game else "🏟 Ground share → no address set",
            f"⚠️ Fines → {dues_svc.FUND} · `{fund}`" if fund else f"⚠️ Fines → {dues_svc.FUND}, no address set"]


# ── To do / settling ─────────────────────────────────────────────────────────

def _home(cid: int, _arg):
    games = dues_svc.unsettled_games(cid)
    rows = dues_svc.all_dues(cid, nonzero_only=True)["balances"]
    owed = [b for b in rows if b["balance"] > 0]
    lines = ["💰 *Dues*"]
    if games:
        lines.append(f"⏳ To settle: {', '.join(_esc_md(g['title'][:40]) for g in games[:3])}"
                     + (f" +{len(games) - 3} more" if len(games) > 3 else ""))
    lines.append(f"🔴 {len(owed)} owe{'s' if len(owed) == 1 else ''} "
                 f"{_money.fmt(cid, sum(b['balance'] for b in owed))}" if owed else "✅ Nobody owes anything")
    lines += _credit_lines(cid, rows)
    lines.append(f"🏦 {dues_svc.FUND}: {_money.fmt(cid, dues_svc.fund_summary(cid)['fund_balance'])}")
    if not dues_svc.pay_addresses(cid)["game"]:
        lines.append("⚠️ No payment address yet — add one in ⚙️ Settings")
    kb = InlineKeyboardMarkup(row_width=2)
    kb.row(_btn(f"💰 Settle {games[0]['title']}"[:40] if len(games) == 1 else
                f"💰 Settle a game{f' ({len(games)})' if games else ''}", "dueshub:settle"))
    kb.row(_btn(f"💵 Who owes{f' ({len(owed)})' if owed else ''}", "dueshub:owe"))
    kb.row(_btn("📒 Money", "dueshub:money"), _btn("⚙️ Settings", "dueshub:settings"))
    return "\n".join(lines), kb


def _credit_lines(cid: int, rows: list) -> list[str]:
    """Who the group owes, so nobody the web page lists is missing here."""
    ahead = [b for b in rows if b["balance"] < 0]
    if not ahead:
        return []
    who = ", ".join(f"{_esc_md(b.get('label') or b['member_name'])} {_money.fmt(cid, -b['balance'])}" for b in ahead[:4])
    return [f"🟢 In credit: {who}" + (f" +{len(ahead) - 4} more" if len(ahead) > 4 else "")]


def _pick(cid: int, _arg):
    from handlers.dues import _fmt_unsettled_label
    games = dues_svc.list_unsettled_games(cid)["games"]
    kb = InlineKeyboardMarkup(row_width=1)
    for g in games[:40]:
        kb.row(_btn(_fmt_unsettled_label(g), f"settle_pick:{g['id']}"))
    _home_row(kb)
    return (f"💰 {len(games)} game{_s(len(games))} waiting to be settled — pick one:" if games
            else "✅ Nothing to settle — every ended game is settled."), kb


def _card(cid: int, rc_id: int):
    """Cost and check on one screen: every sum behind what each player pays."""
    try:
        p = dues_svc.game_preview(cid, rc_id, _drafts.get((cid, rc_id), 0))
    except duesGameAlreadyClosed:
        return _done(cid, rc_id)
    except (incorrectParameter, duesNothingToClose):
        return _home(cid, None)
    m, title, n = _money.fmt, _esc_md(p["title"]), p["in_count"]
    tiers = db.get_penalty_tiers(cid)
    kb = InlineKeyboardMarkup(row_width=2)
    if not n:
        kb.row(_btn("➕ Someone played", f"played_l:{rc_id}:0:c"))
        kb.row(_btn("🗑 Take it off the list", f"settle_empty:{rc_id}"))
        _home_row(kb)
        return f"⚠️ *{title}* has no IN players — nothing to split.\nPlayed without voting? Add them.", kb
    if p["needs_fee"]:
        kb.row(_btn("✏️ Enter ground cost", f"settle_fee:{rc_id}"))
        kb.row(_btn("➕ Someone else played", f"played_l:{rc_id}:0:c"))
        kb.row(*([_btn("⚠️ Penalties", f"settle_pen:{rc_id}")] if tiers else []), _btn("⬅ Dues", "dueshub:home"))
        return (f"💰 *{title}* has no ground cost yet.\n"
                f"Tap below, then reply with the ground cost ({_money.symbol(cid).strip()})."), kb

    lines = [f"💰 *{title}* — check, then settle", "", f"🏟 Ground cost: {m(cid, p['ground_cost'])}"]
    if p["subsidy"]:
        lines.append(f"🏦 {dues_svc.FUND} pays: −{m(cid, p['subsidy'])}")
    lines.append(f"👥 {m(cid, p['ground_cost'] - p['subsidy'])} ÷ {n} player{_s(n)} = *{m(cid, p['per_head'])}/head*"
                 + (f" (rounding {m(cid, p['remainder'])} → {dues_svc.FUND})" if p["remainder"] else ""))
    came = [_esc_md(x["label"]) for x in p["players"] if x["came"]]
    if came:
        lines.append(f"➕ Also played: {', '.join(came)}")
    lines.append(f"📦 Collector: {_collector(cid, p)}")
    if p["penalties"]:
        by_tier: dict = {}
        for x in p["penalties"]:
            by_tier.setdefault((x["tier"], x["amount"]), []).append(_esc_md(x["label"]))
        lines += [f"⚠️ {_esc_md(t)} {m(cid, a)}: {', '.join(who)}" for (t, a), who in by_tier.items()]
    elif tiers:
        lines.append("⚠️ Penalties: none")
    else:
        lines.append("⚠️ Penalties: none set up — `/add_penalty late15 50 mins:15`")
    lines += [""] + money_lines(cid, p["pay_to"], p["collector_name"])

    from handlers.dues import _btn_amount
    kb.row(_btn(f"✅ Settle · {m(cid, p['per_head'])} each",
                f"settle_confirm:{rc_id}:{_btn_amount(cid, p['subsidy'])}:{p['per_head']}"))
    kb.row(_btn("➕ Someone else played", f"played_l:{rc_id}:0:c"))
    kb.row(_btn("✏️ Ground cost", f"settle_fee:{rc_id}"),
           *([_btn("🏦 Fund pays part", f"settle_fund:{rc_id}")] if p["max_subsidy"] else []))
    kb.row(_btn("📦 Collector", f"setcol_l:{rc_id}"),
           *([_btn("⚠️ Penalties", f"settle_pen:{rc_id}")] if tiers else []))
    if p["collector_uid"]:
        kb.row(_btn(("✅" if p["collector_paid_ground"] else "◻") + " They paid the ground", f"setcol_paid:{rc_id}"),
               *([_btn("💳 Their UPI", f"settle_cupi:{rc_id}")] if _money.upi_ok(cid) else []))
    _home_row(kb)
    return "\n".join(lines), kb


def _collector(cid: int, p: dict) -> str:
    if p["collector_name"]:
        return _esc_md(p["collector_name"]) + (
            f" (paid the ground, gets {_money.fmt(cid, p['ground_cost'])} back)" if p["collector_paid_ground"] else "")
    if not any((x["user_id"] or 0) > 0 for x in p["players"]):
        return "none, only guests played"
    return "next in turn" if db.get_or_create_chat(cid).get("collector_rotation") else "nobody picked"


def _collector_pick(cid: int, rc_id: int):
    """The game's IN members who can collect (Telegram users), by id."""
    row = db.get_rollcall_in_chat(rc_id, cid) or {}
    people = [u for u in db.get_rollcall_in_users(rc_id)
              if u.get("proxy_name") is None and isinstance(u.get("user_id"), int) and u["user_id"] > 0][:90]
    names = namesake_labels(people)
    labels = [names.get(u["user_id"]) or u.get("first_name") or str(u["user_id"]) for u in people]
    kb = InlineKeyboardMarkup(row_width=3)
    _name_rows(kb, [_btn(("📦 " if u["user_id"] == row.get("collector_uid") else "") + x[:28],
                         f"setcol:{rc_id}:{u['user_id']}") for u, x in zip(people, labels)], labels)
    title = _esc_md(dues_svc.game_name(cid, row.get("title"), rc_id))
    if not people:
        kb.row(_btn("➕ Someone else played", f"played_l:{rc_id}:0:c"))
    kb.row(_btn("◀ Back", f"setcol_b:{rc_id}"))
    if not people:
        # It asked "Who collects?" over an empty list (owner, 2026-12-29).
        return (f"📦 *{title}* has nobody to collect yet.\nOnly a group member who played can collect, and only guests "
                "played. Leave it: players pay the group's address. If a member played too, add them below."), kb
    return (f"📦 *Who collects the money for {title}?*\nTap a name. Players then pay their share to them."
            + ("\nNobody? Tap Back." if row.get("collector_uid") is None else "")), kb


def _subsidy(cid: int, rc_id: int):
    try:
        p = dues_svc.game_preview(cid, rc_id, _drafts.get((cid, rc_id), 0))
    except Exception:
        return _card(cid, rc_id)
    from handlers.dues import _btn_amount
    kb = InlineKeyboardMarkup(row_width=3)
    # Sized for the currency (₹50/₹100, $5/$10), only what the fund covers.
    amounts = [a for a in (_money.typical(cid, 50), _money.typical(cid, 100)) if a <= p["max_subsidy"]]
    kb.row(*[_btn(_money.fmt(cid, a) if a else "Nothing", f"settle_sub:{rc_id}:{_btn_amount(cid, a)}")
             for a in [0] + amounts])
    kb.row(_btn("✏️ Another amount", f"settle_custom:{rc_id}"), _btn("◀ Back", f"setcol_b:{rc_id}"))
    return (f"🏦 How much of *{_esc_md(p['title'])}* should the fund pay?\n"
            f"{dues_svc.FUND}: {_money.fmt(cid, p['fund_balance'])}."), kb


def _name(cid: int, c: dict) -> str:
    """A settled game's name, ready for a message."""
    return _esc_md(dues_svc.game_name(cid, c.get("title"), c.get("rollcall_id")))


def _done(cid: int, rc_id: int):
    c = db.get_game_closure(rc_id)
    if c is None or c.get("chat_id") != cid:
        return _home(cid, None)
    n = c.get("in_count") or 0
    kb = InlineKeyboardMarkup(row_width=1)
    games = dues_svc.unsettled_games(cid)
    if games:
        kb.row(_btn(f"💰 Next: settle {games[0]['title']}"[:48], f"settle_pick:{games[0]['rollcall_id']}"))
    _home_row(kb)
    return (f"✅ *{_name(cid, c)}* is settled"
            + (f" — {n} player{_s(n)}, {_money.fmt(cid, c.get('per_head') or 0)} each." if n else ".")), kb


# ── Money ────────────────────────────────────────────────────────────────────

_TXN = {"remainder": "Rounding", "rounding": "Rounding", "penalty": "Fine", "expense": "Expense",
        "topup": "Added", "subsidy": "Paid for a game", "adjustment": "Correction", "waiver": "Waived"}


def _fund_line(cid: int, t: dict) -> str:
    sign = "+" if t["amount"] > 0 else "−"
    what = t.get("description") or _TXN.get(t["txn_type"], t["txn_type"])
    return f"{sign}{_money.fmt(cid, abs(t['amount']))} {_esc_md(str(what)[:80])} · {str(t.get('created_at') or '')[:10]}"


def _money_view(cid: int, _arg):
    last = dues_svc.fund_history(cid, limit=3)["transactions"]
    lines = [f"📒 *Money*\n🏦 {dues_svc.FUND}: *{_money.fmt(cid, dues_svc.fund_summary(cid)['fund_balance'])}*"]
    lines += [_fund_line(cid, t) for t in last]
    lines += [""] + money_lines(cid, dues_svc.pay_addresses(cid))
    lines += ["", "Spent something? `/log_expense 150 new balls`", "Add money: `/fund_topup 500 donation`"]
    kb = InlineKeyboardMarkup(row_width=2)
    kb.row(_btn("💵 Who owes", "dueshub:owe"), _btn("📋 All balances", "dueshub:ledger"))
    kb.row(_btn("📜 Fund history", "dueshub:fund"), _btn("🏁 Settled games", "dueshub:games"))
    _home_row(kb)
    return "\n".join(lines), kb


def _ledger(cid: int, page):
    rows = dues_svc.all_dues(cid, nonzero_only=False)["balances"]
    pages = max(1, -(-len(rows) // _LEDGER_PAGE))
    page = max(0, min(int(page or 0), pages - 1))
    why = {(b["user_id"], b["member_name"]): b["why"]
           for b in dues_svc.credits(cid, rows[page * _LEDGER_PAGE:(page + 1) * _LEDGER_PAGE])}
    lines = ["📋 *Everyone's balance*" + (f" ({page + 1}/{pages})" if pages > 1 else "")]
    for b in rows[page * _LEDGER_PAGE:(page + 1) * _LEDGER_PAGE]:
        bal, name = b["balance"], _esc_md(b.get("label") or b["member_name"])
        lines.append(f"🔴 {name} owes {_money.fmt(cid, bal)}" if bal > 0 else
                     f"🟢 {name}: {_money.fmt(cid, -bal)} in credit ({_esc_md(why[(b['user_id'], b['member_name'])])})" if bal < 0 else f"⚪ {name}: settled")
    if not rows:
        lines.append("No dues recorded yet.")
    kb = InlineKeyboardMarkup(row_width=2)
    _pager(kb, "ledger", page, pages)
    _home_row(kb, ("◀ Money", "dueshub:money"))
    return "\n".join(lines), kb


def _fund(cid: int, page):
    total = dues_svc.fund_history(cid, limit=1)["total"]
    pages = max(1, -(-total // _FUND_PAGE))
    page = max(0, min(int(page or 0), pages - 1))
    rows = dues_svc.fund_history(cid, limit=_FUND_PAGE, offset=page * _FUND_PAGE)["transactions"]
    lines = [f"🏦 *{dues_svc.FUND}:* {_money.fmt(cid, dues_svc.fund_summary(cid)['fund_balance'])}"
             + (f" ({page + 1}/{pages})" if pages > 1 else "")]
    lines += [_fund_line(cid, t) for t in rows] or ["Nothing in or out yet."]
    kb = InlineKeyboardMarkup(row_width=2)
    _pager(kb, "fund", page, pages)
    _home_row(kb, ("◀ Money", "dueshub:money"))
    return "\n".join(lines), kb


def _games(cid: int, _arg):
    games = db.get_game_closures(cid)[::-1][:10]
    kb = InlineKeyboardMarkup(row_width=1)
    for c in games:
        when = str(c.get("closed_at") or c.get("created_at") or "")[:10]
        kb.row(_btn(f"{dues_svc.game_name(cid, c.get('title'), c['rollcall_id'])[:28]} · {when} · {_money.fmt(cid, c.get('per_head') or 0)} each",
                    f"dueshub:game:{c['rollcall_id']}"))
    _home_row(kb, ("◀ Money", "dueshub:money"))
    return ("🏁 *Settled games* — tap one:" if games else "🏁 No settled games yet."), kb


def _game(cid: int, rc_id):
    c = db.get_game_closure(int(rc_id or 0))
    if c is None or c.get("chat_id") != cid:
        return _games(cid, None)
    n, m = c.get("in_count") or 0, _money.fmt
    lines = [f"🏁 *{_name(cid, c)}*",
             f"🏟 Ground cost: {m(cid, c.get('ground_cost') or 0)}"
             + (f", {dues_svc.FUND} paid {m(cid, c['subsidy'])}" if c.get("subsidy") else ""),
             f"👥 {n} player{_s(n)}, {m(cid, c.get('per_head') or 0)} each"]
    if c.get("collector_name"):
        lines.append(f"📦 Collector: {_esc_md(dues_svc.collector_label(cid, c))}"
                     + (" (paid the ground)" if c.get("collector_paid_ground") else ""))
    lines += money_lines(cid, dues_svc.game_addresses(cid, c), dues_svc.collector_label(cid, c))
    kb = InlineKeyboardMarkup(row_width=2)
    if n:
        kb.row(_btn("➕ Someone else played", f"played_l:{c['rollcall_id']}:0:g"))
    kb.row(_btn("🖼 Post the balance sheet", f"dueshub:pic:{c['rollcall_id']}"))
    kb.row(_btn("↩️ Reverse this settlement", f"dueshub:undo:{c['rollcall_id']}"))
    _home_row(kb, ("◀ Settled games", "dueshub:games"))
    return "\n".join(lines), kb


def _undo(cid: int, rc_id):
    kb = InlineKeyboardMarkup(row_width=2)
    try:
        c = dues_svc.require_cancellable(cid, int(rc_id or 0))
    except Exception as exc:
        _home_row(kb, ("◀ Settled games", "dueshub:games"))
        return f"⚠️ {_esc_md(str(exc))}", kb
    n = c.get("in_count") or 0
    kb.row(_btn("↩️ Yes, reverse it", f"cgd_go:{c['rollcall_id']}"), _btn("Keep it", f"dueshub:game:{c['rollcall_id']}"))
    return (f"↩️ *Reverse {_name(cid, c)}?*\n"
            f"The {_money.fmt(cid, c.get('per_head') or 0)} charged to {n} player{_s(n)} comes off. "
            "Payments already made stay as credit, penalties stay, and you can settle it again."), kb


# ── Settings ─────────────────────────────────────────────────────────────────

_TOGGLES = (("nudge", "weekly_nudge", "Sunday reminder"),
            ("report", "weekly_report", "Sunday balances"),
            ("record", None, "Dues record file"),
            ("rotate", "collector_rotation", "Take turns collecting"),
            ("self", None, "Members mark themselves paid"))


def _is_on(cid: int, s: dict, key: str, field: str | None) -> bool:
    if key == "record":
        from services import dues_record
        return dues_record.is_on(cid)
    return s["dues_self_paid_mode"] == "auto" if key == "self" else bool(s[field])


def _settings(cid: int, _arg):
    s, tiers = dues_svc.get_dues_settings(cid), db.get_penalty_tiers(cid)
    upi = _money.upi_ok(cid)
    lines = ["⚙️ *Dues settings*",
             f"💳 Game money: `{s['upi_vpa']}`" if s["upi_vpa"] else "💳 Game money: *no address yet*",
             f"🏦 {dues_svc.FUND} (fines): `{s['treasury_upi']}`" if s["treasury_upi"]
             else f"🏦 {dues_svc.FUND} (fines): same as game money",
             f"⚠️ Penalties: {', '.join(_esc_md(t['name']) + ' ' + _money.fmt(cid, t['amount']) for t in tiers) or 'none'}",
             f"🔢 Each share: {dues_svc.round_text(cid, s['dues_round_step'])} (`/set_round_step`)",
             "", "_A game's own collector UPI, if you add one, is used for that game's cost._"]
    if not upi:
        lines[-1] = "Change where money goes: `/set_upi` · `/set_treasury_upi`"
    kb = InlineKeyboardMarkup(row_width=1)
    if upi:
        kb.row(_btn("💳 Game UPI", "dueshub:upi:group"), _btn("🏦 Fines UPI", "dueshub:upi:fund"))
    kb.row(_btn("⚠️ Penalties", "dueshub:pen"), _btn("🔔 Remind now", "dueshub:remind"))
    for key, field, label in _TOGGLES:
        on = _is_on(cid, s, key, field)
        kb.row(_btn(f"{'✅' if on else '◻'} {label}", f"dueshub:set:{key}:{0 if on else 1}"))
    _home_row(kb)
    return "\n".join(lines), kb


def _penalties(cid: int, _arg):
    tiers = db.get_penalty_tiers(cid)
    lines = ["⚠️ *Penalties*"]
    for t in tiers:
        when = ("no-show" if t.get("is_ditch") else
                f"from {t['late_minutes_threshold']} min late" if t.get("late_minutes_threshold") else "")
        note = _esc_md(t.get("description") or when)
        lines.append(f"{'🔴' if t.get('is_ditch') else '🟡'} *{_esc_md(t['name'])}* {_money.fmt(cid, t['amount'])}"
                     + (f" — {note}" if note else ""))
    lines += ["" if tiers else "None yet.",
              "Add or change: `/add_penalty late15 75 mins:15`",
              "No-show: `/add_penalty noshow 200 ditch`", "Remove: `/remove_penalty late15`"]
    kb = InlineKeyboardMarkup(row_width=2)
    _home_row(kb, ("◀ Settings", "dueshub:settings"))
    return "\n".join(lines), kb


def _remind(cid: int, _arg):
    owed = [b for b in dues_svc.all_dues(cid, nonzero_only=True)["balances"] if b["balance"] > 0]
    kb = InlineKeyboardMarkup(row_width=2)
    ago = dues_svc.reminded_hours_ago(cid)
    if owed and ago is not None and 0 <= ago < dues_svc.REMIND_GAP_HOURS:
        from handlers.dues import reminded_text
        _home_row(kb, ("◀ Settings", "dueshub:settings"))
        return f"🔕 {reminded_text(ago)}", kb
    if owed:
        kb.row(_btn("🔔 Send it", "dueshub:remind_go"), _btn("◀ Back", "dueshub:settings"))
        return (f"🔔 Remind {len(owed)} {'person' if len(owed) == 1 else 'people'} who "
                f"owe{'s' if len(owed) == 1 else ''} {_money.fmt(cid, sum(b['balance'] for b in owed))}?\n"
                "One post here that tags each of them once."), kb
    _home_row(kb, ("◀ Settings", "dueshub:settings"))
    return "✅ Nobody owes anything, so there's nobody to remind.", kb


_VIEWS = {"home": _home, "pick": _pick, "card": _card, "collector": _collector_pick, "subsidy": _subsidy,
          "done": _done, "money": _money_view, "ledger": _ledger, "fund": _fund, "games": _games, "game": _game,
          "undo": _undo, "settings": _settings, "pen": _penalties, "remind": _remind}
# What a button may open directly; the rest go through handlers that check
# the game first.
_OPEN = {"home", "money", "ledger", "fund", "games", "game", "undo", "settings", "pen", "remind"}


# ── Drawing ──────────────────────────────────────────────────────────────────

def release(cid: int, mid) -> None:
    """The message shows something else now: whatever was tracking it stops,
    and a question asked in it is no longer waiting for an answer."""
    from handlers import payment_panel, penalty_panel
    from handlers.dues import _pending_upi_input
    from handlers.players import _pending_player_input
    for held in (_views, payment_panel._sessions, penalty_panel._sessions):
        held.pop((cid, mid), None)
    if mid is not None:
        for pending in (_pending_subsidy_input, _pending_upi_input, _pending_player_input):
            for k in [k for k, v in pending.items() if k[0] == cid and v.get("mid") == mid]:
                pending.pop(k, None)


def _track(cid: int, mid: int, view: str, arg, drawn) -> None:
    _views.pop((cid, mid), None)
    _views[(cid, mid)] = {"view": view, "arg": arg, "drawn": drawn}
    while len(_views) > _MAX_VIEWS:
        _views.pop(next(iter(_views)))


async def show(cid: int, mid: int | None, view: str, arg=None) -> int:
    """Draw a view in that message — a new one without it, or when it can't
    be edited (deleted, too old). Returns the message id."""
    text, kb = _VIEWS[view](cid, arg)
    release(cid, mid)
    drawn = (text, markup_sig(kb))
    if mid is not None:
        _track(cid, mid, view, arg, drawn)      # before the edit: live_sync may run meanwhile
        if await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown"):
            return mid
        _views.pop((cid, mid), None)
    sent = await send_md_fallback(cid, text, reply_markup=kb)
    _track(cid, sent.message_id, view, arg, drawn)
    return sent.message_id


async def ask(cid: int, mid: int, text: str, back: str) -> None:
    """A question answered by a reply, in the same message."""
    release(cid, mid)
    _track(cid, mid, "ask", None, None)
    kb = InlineKeyboardMarkup(row_width=1)
    kb.row(_btn("◀ Back", back))
    await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")


def set_draft(cid: int, rc_id: int, subsidy: int) -> None:
    _drafts.pop((cid, rc_id), None)
    if subsidy:
        _drafts[(cid, rc_id)] = subsidy
    while len(_drafts) > _MAX_DRAFTS:
        _drafts.pop(next(iter(_drafts)))


async def sync_views(cid: int) -> None:
    """live_sync: redraw this chat's /dues messages whose content changed."""
    for (c, mid), v in list(_views.items()):
        if c != cid or v["drawn"] is None:
            continue
        text, kb = _VIEWS[v["view"]](cid, v["arg"])
        now = (text, markup_sig(kb))
        if now == v["drawn"]:
            continue
        v["drawn"] = now
        await safe_edit_text(cid, mid, text, reply_markup=kb, parse_mode="Markdown")


# ── Buttons ──────────────────────────────────────────────────────────────────

def _apply_setting(cid: int, key: str, on: bool, user) -> None:
    """One switch, on the functions the typed commands and the web page use."""
    name = user.first_name or user.username or "Admin"
    if key in ("nudge", "report"):
        dues_svc.set_weekly(cid, key, on, user.id, name)
    elif key == "record":
        from services import dues_record
        dues_record.set_on(cid, on, user.id, name)
    elif key == "rotate":
        dues_svc.set_collector_rotation(cid, on)
        db.log_admin_action(cid, user.id, name, "collector_rotation", details="on" if on else "off")
    elif key == "self":
        mode = "auto" if on else "off"
        db.update_chat_settings(cid, dues_self_paid_mode=mode)
        db.log_admin_action(cid, user.id, name, "set_dues_self_paid_mode", details=mode)


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("dueshub:"))
async def dues_hub_callback(call):
    try:
        cid, mid = call.message.chat.id, call.message.message_id
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(call.id, "⛔ Admins only", show_alert=True)
            return
        if not db.get_or_create_chat(cid).get("dues_enabled"):
            await bot.answer_callback_query(call.id, "Dues is off for this group.", show_alert=True)
            return
        _, view, *rest = call.data.split(":")
        arg = rest[0] if rest else None
        view = {"setup": "settings"}.get(view, view)      # buttons from before
        if view == "settle":
            games = dues_svc.list_unsettled_games(cid)["games"]
            if not games:
                await bot.answer_callback_query(
                    call.id, "✅ Nothing to settle. A game shows up here when its rollcall ends.", show_alert=True)
                return
            await bot.answer_callback_query(call.id)
            if len(games) == 1:
                from handlers.dues import _begin_settlement
                await _begin_settlement(cid, games[0]["id"], games[0]["title"], mid=mid)
            else:
                await show(cid, mid, "pick")
        elif view == "owe":
            await bot.answer_callback_query(call.id)
            from handlers.payment_panel import send_payment_panel
            await send_payment_panel(cid, mid=mid)
        elif view == "set" and len(rest) == 2 and rest[0] in {t[0] for t in _TOGGLES}:
            _apply_setting(cid, rest[0], rest[1] == "1", call.from_user)
            await bot.answer_callback_query(call.id, "On" if rest[1] == "1" else "Off")
            await show(cid, mid, "settings")
        elif view == "upi" and arg in ("group", "fund"):
            from handlers.dues import _pending_upi_input
            await bot.answer_callback_query(call.id)
            await ask(cid, mid, "💳 *Where should players pay "
                      + ("for games" if arg == "group" else "fines")
                      + "?*\n\nReply here with the UPI id, like `name@okbank`.", "dueshub:settings")
            _prune_pending(_pending_upi_input)
            _pending_upi_input[(cid, call.from_user.id)] = {
                "which": arg, "mid": mid, "_ts": datetime.now().timestamp()}
        elif view == "remind_go":
            from handlers.dues import reminded_text, send_dues_reminder
            r = await send_dues_reminder(cid)
            await bot.answer_callback_query(
                call.id, "🔔 Sent" if r["sent"] else reminded_text(r["hours_ago"]) if r["owed"] else "Nobody owes anything",
                show_alert=not r["sent"])
            await show(cid, mid, "home")
        elif view == "pic" and (arg or "").isdigit():
            c = db.get_game_closure(int(arg))
            await bot.answer_callback_query(call.id)
            if c is not None and c.get("chat_id") == cid:
                from handlers.dues import _send_close_receipt
                await _send_close_receipt(cid, {**c, "fund_balance_after": dues_svc.fund_summary(cid)["fund_balance"]})
        elif view in _OPEN and (arg is None or arg.isdigit()):
            await bot.answer_callback_query(call.id)
            await show(cid, mid, view, arg)
        else:
            await bot.answer_callback_query(call.id)
    except Exception as exc:
        logging.exception("dues_hub_callback error")
        await reply_error(call.message, exc)
