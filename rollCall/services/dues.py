"""
Dues & Treasury services — fee splitting, ledger mutations, fund management.

Framework-agnostic: primitives in, dicts out, no telebot, no Markdown.
Every mutating function returns an 'announcement' key with the plain-text
group-post string so handlers can post it without re-building the message.

Append-only ledger invariant: never UPDATE/DELETE dues_entries or
fund_transactions. Corrections are compensating entries (negative amounts).
"""
from __future__ import annotations

import json
import logging
import re
from typing import Optional

import db
from utils.text import csv_cell, esc_md as _esc_md
from exceptions import (
    duesGameAlreadyClosed, duesTooMuch,
    duesNothingToClose,
    incorrectParameter,
    insufficientPermissions,
    parameterMissing,
    staleAmount,
)
from rollcall_manager import manager
import money as _money


# ── Pure math ────────────────────────────────────────────────────────────────

def compute_shares(
    ground_cost: int,
    subsidy: int,
    in_count: int,
    step: int = 10,
) -> tuple[int, int]:
    """Return (per_head, remainder) for a game.

    per_head is rounded UP to the nearest `step`.
    remainder = per_head * in_count - net  (always ≥ 0, credited to fund).
    """
    if in_count <= 0:
        raise parameterMissing("No players IN — cannot split costs.")
    if step <= 0:
        step = 1
    net = ground_cost - subsidy
    raw = -(-net // in_count)           # ceiling division, integer-only
    per_head = -(-raw // step) * step   # round raw up to next step
    # Defensive floor — callers are expected to validate subsidy <= ground_cost
    # before calling (close_game does), but a negative per_head should never
    # be possible to produce even if a future caller skips that check.
    per_head = max(per_head, 0)
    remainder = per_head * in_count - net
    return per_head, remainder


# ── Member resolution ────────────────────────────────────────────────────────

def _resolve_member(
    chat_id: int,
    token: str,
    dues_names: list[str] | None = None,
) -> dict:
    """Resolve a name/handle token to a member dict.

    Tries, in order:
      1. @username or first_name match against currently-active chat members
         (real users who've voted at least once and haven't been detected as
         having left the group).
      2. Match against anyone who already has dues ledger history
         (get_all_dues_balances) — covers proxies with prior entries AND real
         users no longer "active" (e.g. left the group after running up a
         balance). Returns their actual historical user_id either way, so a
         departed real user resolves correctly instead of being silently
         downgraded to a proxy-style user_id=None match that then can't find
         their balance (their entries have a real user_id, not None).
      3. Case-insensitive match against `dues_names` — an *additional* name
         list the caller supplies for identities not yet in ledger history,
         e.g. a proxy just /sif'd in for the current game and never charged
         anything before. Callers should pass `_known_proxy_names(chat_id)`
         here, not their own get_all_dues_balances scan (step 2 already
         covers that, with the correct user_id).

    Returns: {'user_id': int|None, 'member_name': str}
    Raises:  incorrectParameter if ambiguous or not found.
    """
    handle = token.strip().startswith("@")
    token = token.lstrip("@").strip()
    token_lower = token.lower()
    if handle:                      # "@amit_k" is that member, whoever is called amit_k
        by_handle = [m for m in db.get_active_members(chat_id) if (m.get("username") or "").lower() == token_lower]
        if len(by_handle) == 1:
            m = by_handle[0]
            return _canonicalize_member(chat_id, m["user_id"], m.get("first_name") or token)

    # 1. Currently-active real users
    active = db.get_active_members(chat_id)
    real_matches = [
        m for m in active
        if (m.get("username") or "").lower() == token_lower
        or (m.get("first_name") or "").lower() == token_lower
    ]
    if len(real_matches) == 1:
        m = real_matches[0]
        guest = next((r for r in db.get_all_dues_balances(chat_id, nonzero_only=False)
                      if r["user_id"] is None and (r["member_name"] or "").strip().lower() == token_lower), None)
        if guest is not None:       # money must never go to the wrong one of the two
            raise incorrectParameter(
                f"There are two: {name_of(chat_id, {'user_id': m['user_id'], 'member_name': m['first_name']})} and "
                f"{name_of(chat_id, guest)}. {_pick_hint([m])}")
        return _canonicalize_member(chat_id, m["user_id"], m.get("first_name") or token)
    if len(real_matches) > 1:
        names = ", ".join(name_of(chat_id, {"user_id": m["user_id"], "member_name": m.get("first_name")})
                          for m in real_matches)
        raise incorrectParameter(f"'{token}' is the name of multiple members: {names}. {_pick_hint(real_matches)}")

    # 2. Ledger history — proxies with prior entries, or real users no longer active
    history = db.get_all_dues_balances(chat_id, nonzero_only=False)
    hist_matches = [r for r in history if (r.get("member_name") or "").lower() == token_lower]
    if len(hist_matches) == 1:
        r = hist_matches[0]
        return _canonicalize_member(chat_id, r.get("user_id"), r["member_name"])
    if len(hist_matches) > 1:
        names = ", ".join(name_of(chat_id, r) for r in hist_matches)
        raise incorrectParameter(f"'{token}' is ambiguous in dues history: {names}.")

    # 3. Extra known names not yet in ledger history
    if dues_names:
        proxy_matches = [n for n in dues_names if n.lower() == token_lower]
        if len(proxy_matches) == 1:
            return _canonicalize_member(chat_id, None, proxy_matches[0])
        if len(proxy_matches) > 1:
            raise incorrectParameter(f"'{token}' is ambiguous in dues history.")

    raise incorrectParameter(
        f"'{token}' not found. Use the exact first name, @username, or proxy name."
    )


def _pick_hint(members: list) -> str:
    handles = [m["username"] for m in members if m.get("username")]
    return (f"Use @{handles[0]}, or tap" if len(handles) == 1 else "Use their @username, or tap" if handles else "Tap") \
        + " the right one in /dues or on the web page."


def _canonicalize_member(chat_id: int, user_id: int | None, member_name: str) -> dict:
    """Resolve a raw (user_id, member_name) identity through any active
    merge (see services/identity.py) before it's used for a dues write.

    Real-user identities are always already canonical (a no-op). A merged
    proxy name folds onto its canonical identity so `/mark_paid <old-alias>`
    after a merge attributes the new ledger row to the merged person
    instead of forking the ledger under a dead alias spelling — the one
    deliberate write-path exception to "merges only affect reads" (voting
    and ghost-increment stay untouched)."""
    if user_id is not None:
        return {"user_id": user_id, "member_name": member_name}
    from services.identity import resolve_canonical
    group = resolve_canonical(chat_id, proxy_name=member_name)
    if group["kind"] == "user":
        return {"user_id": group["user_id"], "member_name": member_name}
    return {"user_id": None, "member_name": group["proxy_name"]}


def _known_proxy_names(chat_id: int) -> list[str]:
    """Proxy names resolvable by name even with zero prior ledger history —
    anyone currently IN (or OUT/MAYBE/waitlisted) on an active rollcall, or IN
    on an ended-but-unsettled one. Without this, a first-time proxy (e.g. just
    /sif'd in) can't be targeted by /waive, /add_adhoc, /reimburse,
    /mark_paid, /set_collector, /mark_penalty, or their web-UI equivalents
    until they already have a dues_entries row."""
    names: set[str] = set()
    try:
        for rc in manager.get_rollcalls(chat_id):
            for lst in (rc.inList, rc.outList, rc.maybeList, getattr(rc, "waitList", [])):
                for u in lst:
                    if not isinstance(u.user_id, int):
                        names.add(u.name)
    except Exception:
        logging.exception("_known_proxy_names: active rollcall scan failed")
    try:
        for row in db.get_unsettled_rollcalls(chat_id):
            for r in db.get_rollcall_in_users(row["id"]):
                proxy_name = r.get("proxy_name")
                if proxy_name:
                    names.add(proxy_name)
    except Exception:
        logging.exception("_known_proxy_names: unsettled rollcall scan failed")
    return list(names)


# ── Settings ─────────────────────────────────────────────────────────────────

_UPI_RE = re.compile(r"^[a-zA-Z0-9.\-_]{2,}@[a-zA-Z]{2,}$")


def _payment_handle(chat_id: int, vpa: str, example: str) -> str:
    """Where to pay. INR groups: a UPI VPA (name@bank — the QR and upi://
    link need one). Other currencies have no UPI, so any short payment handle
    is accepted (revolut.me/x, paypal.me/x, bank details)."""
    vpa = (vpa or "").strip()
    if _money.upi_ok(chat_id):
        if not _UPI_RE.match(vpa):
            raise incorrectParameter(
                f"Invalid UPI VPA. Expected format: yourname@bankname  (e.g. {example})")
        return vpa
    if not 2 <= len(vpa) <= 120 or "\n" in vpa or "`" in vpa:
        raise incorrectParameter(
            "Give where to pay in one line (2–120 characters), e.g. revolut.me/ravi or paypal.me/ravi.")
    return vpa


@db.atomic
def set_upi(chat_id: int, vpa: str, admin_uid: int, admin_name: str, settled_too: bool = False) -> dict:
    """Set the fallback group payment handle (shown when no collector one is set).

    Games already settled keep the address they were settled with (owner,
    2026-12-30: an old game's QR must not pay whoever collects now).
    settled_too: the old address was wrong or is gone, move them as well."""
    vpa = _payment_handle(chat_id, vpa, "amit@upi, 9876543210@paytm")
    old = get_dues_settings(chat_id).get("upi_vpa")
    note = ""
    if settled_too:
        db.freeze_group_upi(chat_id, None)
        note = "\nSettled games use it too."
    elif old and old != vpa and db.freeze_group_upi(chat_id, old):
        note = f"\nGames already settled keep `{old}`. To move them too: `/set_upi {vpa} all`"
    db.update_chat_settings(chat_id, upi_vpa=vpa)
    db.log_admin_action(chat_id, admin_uid, admin_name, "set_upi", details=vpa)
    what = "Group UPI" if _money.upi_ok(chat_id) else "Group payment details"
    return {"upi_vpa": vpa, "announcement": f"💳 {what} set: `{vpa}`{note}"}


def set_treasury_upi(chat_id: int, vpa: str, admin_uid: int, admin_name: str) -> dict:
    """Set the treasury payment handle — shown on penalty/fund announcements."""
    vpa = _payment_handle(chat_id, vpa, "treasurer@upi")
    db.update_chat_settings(chat_id, treasury_upi=vpa)
    db.log_admin_action(chat_id, admin_uid, admin_name, "set_treasury_upi", details=vpa)
    what = "Treasury UPI" if _money.upi_ok(chat_id) else "Treasury payment details"
    return {"treasury_upi": vpa, "announcement": f"🏦 {what} set: `{vpa}`"}


def set_currency(chat_id: int, code: str, admin_uid: int, admin_name: str) -> dict:
    """Set the group's currency (money.CURRENCIES). Allowed only while the
    group has no money on record (dues ledger, fund): stored amounts are whole
    numbers of the currency's smallest unit, so switching later would re-read
    them at another scale — and the ledger is append-only, never rewritten.

    On a switch the rounding step resets to the currency's default and
    penalty tier amounts are re-sized the way defaults are (money.typical:
    ₹50 → $5, ₹200 → $20) for the admin to review; nothing else holds money
    yet."""
    code = (code or "").strip().upper()
    if code not in _money.CURRENCIES:
        raise incorrectParameter(
            f"Unknown currency '{code}'. Choose one of: {', '.join(sorted(_money.CURRENCIES))}.")
    old = _money.currency_of(chat_id)
    if code == old:
        return {"currency": code, "changed": False,
                "announcement": f"💱 Currency is already {code} ({_money.symbol(chat_id)})."}
    if db.chat_has_money(chat_id):
        raise incorrectParameter(
            f"This group already has money on record in {old}, so its currency can't change "
            "(the ledger is permanent and every amount is stored in that currency).")
    old_dec, old_step = _money.decimals(chat_id), _money.CURRENCIES[old][2]
    tiers = db.get_penalty_tiers(chat_id) or []      # read in the old currency
    step = _money.default_step(code, exact=db.get_or_create_chat(chat_id).get("paise") == 1)
    db.update_chat_settings(chat_id, currency=code, dues_round_step=step)
    _money.forget(chat_id)
    new_dec, new_step = _money.decimals(chat_id), _money.CURRENCIES[code][2]
    for t in tiers:
        whole_old = int(t["amount"]) / 10 ** old_dec
        whole_new = max(1, round(whole_old * new_step / old_step))
        db.upsert_penalty_tier(chat_id, t["name"], whole_new * 10 ** new_dec,
                               t.get("description"), t.get("late_minutes_threshold"),
                               bool(t.get("is_ditch")))
    db.log_admin_action(chat_id, admin_uid, admin_name, "set_currency", details=f"{old} → {code}")
    note = ("\nPenalty amounts were re-sized for the new currency — check them with /penalties."
            if tiers else "")
    return {"currency": code, "changed": True,
            "announcement": (f"💱 Currency set to {code} ({_money.symbol(chat_id)}). "
                             f"Amounts can have {_money.decimals(chat_id)} decimal(s); "
                             f"rounding step {round_text(chat_id, step)}.{note}")}


def clear_treasury_upi(chat_id: int, admin_uid: int, admin_name: str) -> dict:
    """Penalties and fund money go to the group's address again."""
    db.update_chat_settings(chat_id, treasury_upi=None)
    db.log_admin_action(chat_id, admin_uid, admin_name, "set_treasury_upi", details="cleared")
    return {"treasury_upi": None, "announcement": f"🏦 Penalties and {FUND} money now go to the group's payment address."}


def set_weekly(chat_id: int, what: str, on: bool, admin_uid: int, admin_name: str) -> None:
    """The Sunday posts: what="nudge" (reminder + DMs, /dues_nudges) or
    "report" (balances snapshot, /dues_report)."""
    column = {"nudge": "dues_weekly_nudge", "report": "dues_report_enabled"}[what]
    db.update_chat_settings(chat_id, **{column: 1 if on else 0})
    db.log_admin_action(chat_id, admin_uid, admin_name, column, details="on" if on else "off")


def round_text(chat_id: int, step: int) -> str:
    """How a share is rounded, in words: "₹10", or exact."""
    return "exact (to the paisa)" if step == 1 and _money.in_paise(chat_id) else _money.fmt(chat_id, step)


def set_round_step(chat_id: int, step: int, admin_uid: int, admin_name: str) -> dict:
    """Set the rounding step for per-head fee calculation."""
    if step <= 0:
        raise incorrectParameter("Round step must be a positive integer.")
    db.update_chat_settings(chat_id, dues_round_step=step)
    db.log_admin_action(chat_id, admin_uid, admin_name, "set_round_step", details=str(step))
    return {"dues_round_step": step, "announcement": f"⚙️ Round step set to {round_text(chat_id, step)}"}


def get_dues_settings(chat_id: int) -> dict:
    """Return current dues-related chat settings."""
    row = db.get_or_create_chat(chat_id)
    return {
        "upi_vpa": row.get("upi_vpa"),
        "treasury_upi": row.get("treasury_upi"),
        "dues_round_step": row.get("dues_round_step") or 10,
        "dues_self_paid_mode": row.get("dues_self_paid_mode") or "auto",
        "weekly_nudge": bool(row.get("dues_weekly_nudge")),
        "weekly_report": bool(row.get("dues_report_enabled")),
        "collector_rotation": bool(row.get("collector_rotation")),
    }


def close_preview(chat_id: int) -> dict:
    """Return per-head math for the next closeable game without writing anything.

    Checks the active rollcall first; falls back to the latest ended-but-not-closed
    rollcall. Returns {'available': False} when nothing is closeable.
    """
    settings = get_dues_settings(chat_id)
    step = settings["dues_round_step"]

    active_rcs = manager.get_rollcalls(chat_id)
    if active_rcs:
        rc = active_rcs[0]
        ground_cost = _parse_ground_cost(rc.event_fee, chat_id)
        in_count = len(rc.inList)
        if ground_cost > 0 and in_count > 0:
            fund = fund_summary(chat_id)
            per_head, remainder = compute_shares(ground_cost, 0, in_count, step)
            return {
                "title": rc.title,
                "ground_cost": ground_cost,
                "in_count": in_count,
                "per_head": per_head,
                "remainder": remainder,
                "fund_balance": fund["fund_balance"],
                "has_active": True,
                "available": True,
            }

    row = db.get_latest_closeable_rollcall(chat_id)
    if not row:
        return {"available": False, "title": "", "ground_cost": 0, "in_count": 0,
                "per_head": 0, "remainder": 0, "fund_balance": 0, "has_active": False}
    ground_cost = _parse_ground_cost(row.get("event_fee"), chat_id)
    in_members = db.get_rollcall_in_users(row["id"])
    in_count = len(in_members)
    if ground_cost <= 0 or in_count <= 0:
        return {"available": False, "title": row.get("title", ""), "ground_cost": ground_cost,
                "in_count": in_count, "per_head": 0, "remainder": 0,
                "fund_balance": 0, "has_active": False}
    fund = fund_summary(chat_id)
    per_head, remainder = compute_shares(ground_cost, 0, in_count, step)
    return {
        "title": row.get("title", ""),
        "ground_cost": ground_cost,
        "in_count": in_count,
        "per_head": per_head,
        "remainder": remainder,
        "fund_balance": fund["fund_balance"],
        "has_active": False,
        "available": True,
    }


# ── Game close ───────────────────────────────────────────────────────────────

# First amount-shaped token: digits, optionally comma-grouped, optionally with
# a decimal part. Comma grouping is validated separately (Western 1,200 /
# 12,000 and Indian 1,20,000) so a stray "1,2" is never read as 12.
_FEE_TOKEN = re.compile(r"\d+(?:,\d+)*(?:\.\d+)?")
_FEE_GROUPING = re.compile(r"^(?:\d{1,3}(?:,\d{3})+|\d{1,2}(?:,\d{2})*,\d{3})$")
# Shorthand multipliers ("1.2k", "2 lakh") — refuse rather than guess.
_FEE_MULTIPLIER = re.compile(r"^\s*(?:k|l|lakhs?|lacs?|m|mn|cr|crores?)\b", re.IGNORECASE)


def game_name(chat_id: int, title: str | None, rollcall_id: int | None = None) -> str:
    """What to call a game: its title, else its date. "<Empty>" (a rollcall
    opened without a title) told nobody which game was meant."""
    if title and title != "<Empty>":
        return title
    from services import review
    row = db.get_rollcall(rollcall_id) if rollcall_id is not None else None
    day = review.game_day(row, review._group_tz(chat_id)) if row else None
    return f"Game of {day.day} {day:%b}" if day else "Game"


def game_on(chat_id: int, title: str | None, rollcall_id: int | None) -> str:
    """A game told apart from others of the same title: "Turf on 12 Dec", and
    of the same day: "Turf on 12 Dec, 7:30 PM", or "(2)" when the times don't
    tell them apart."""
    name = game_name(chat_id, title, rollcall_id)
    row = db.get_rollcall(rollcall_id) if rollcall_id is not None else None
    if row is None:
        return name
    from services import review
    tz = review._group_tz(chat_id)
    day = review.game_day(row, tz)
    if day is None:
        return name
    # Untitled is already "Game of 12 Dec", and some titles carry the day.
    if title and title != "<Empty>" and not re.search(rf"\b0?{day.day}(st|nd|rd|th)?[ -]{day:%b}", title, re.I):
        name = f"{name} on {day.day} {day:%b}"
    same = [r for r in db.get_games_titled(chat_id, title) if review.game_day(r, tz) == day]
    if len(same) < 2 or all(r["id"] != rollcall_id for r in same):
        return name

    def clock(r):
        at = review._as_dt(r.get("finalize_date"))
        return f"{at.hour % 12 or 12}:{at:%M} {at:%p}" if at else None
    times = [clock(r) for r in same]
    n = [r["id"] for r in same].index(rollcall_id)
    return f"{name}, {times[n]}" if None not in times and len(set(times)) == len(times) else f"{name} ({n + 1})"


def parse_fee_amount(event_fee, decimals: int = 0) -> int | None:
    """Read the ground cost out of free-text event_fee, in the group's stored
    units (money.py): whole rupees for INR (decimals=0), cents for USD.

    Takes the FIRST amount in the text, so "600 + shuttles 200" → 600, and
    understands thousands separators and currency marks: "1,200" → 1200,
    "₹1,20,000" → 120000, "Rs. 1500.00" → 1500, "$120.50" → 12050 (USD).

    Returns None when there is no amount or it is ambiguous — "1.2k",
    "2 lakh", more decimals than the currency has ("1500.50" in INR), a
    malformed grouping like "1,2". Reading the first digit group of "1,200"
    as 1 used to under-charge a whole game silently; refusing makes the
    admin restate the fee instead.
    """
    if event_fee is None:
        return None
    text = str(event_fee)
    m = _FEE_TOKEN.search(text)
    if not m:
        return None
    token = m.group()
    if _FEE_MULTIPLIER.match(text[m.end():]):
        return None
    whole, _, frac = token.partition(".")
    frac = frac.rstrip("0")
    if len(frac) > decimals:
        return None
    if "," in whole:
        if not _FEE_GROUPING.match(whole):
            return None
        whole = whole.replace(",", "")
    return int(whole) * 10 ** decimals + (int(frac.ljust(decimals, "0")) if decimals else 0)


def _parse_ground_cost(event_fee, chat_id=None) -> int:
    """Ground cost from event_fee text, in the group's stored units; 0 when
    unreadable (see parse_fee_amount)."""
    dec = _money.decimals(chat_id) if chat_id is not None else 0
    return parse_fee_amount(event_fee, dec) or 0


def _in_list_from_active_rc(rc) -> list[dict]:
    """Build a flat list of IN members from the in-memory RollCall object."""
    # uid → display name map for owner reference in proxy memos
    uid_to_name = {}
    for u in rc.inList:
        uid = u.user_id if isinstance(u.user_id, int) else None
        if uid is not None:
            uid_to_name[uid] = u.name or u.first_name or str(uid)

    members = []
    for u in rc.inList:
        uid = u.user_id if isinstance(u.user_id, int) else None
        name = u.name or u.first_name or str(uid)
        if uid is None:
            owner_id = None
            if hasattr(rc, "proxy_owners") and rc.proxy_owners:
                owner_id = rc.proxy_owners.get(u.name)
            owner_name = uid_to_name.get(owner_id) if owner_id else None
            members.append({
                "user_id": None, "member_name": name,
                "proxy_owner_id": owner_id, "proxy_owner_name": owner_name,
            })
        else:
            members.append({
                "user_id": uid, "member_name": name,
                "proxy_owner_id": None, "proxy_owner_name": None,
            })
    return members


def _in_list_from_db(rollcall_id: int) -> list[dict]:
    """Build a flat list of IN members from a persisted (ended) rollcall."""
    rows = db.get_rollcall_in_users(rollcall_id)
    uid_to_name = {
        r["user_id"]: (r.get("first_name") or str(r["user_id"]))
        for r in rows if r.get("user_id") is not None
    }
    members = []
    for r in rows:
        if r.get("proxy_name") is not None:
            owner_id = r.get("proxy_owner_id")
            owner_name = uid_to_name.get(owner_id) if owner_id else None
            members.append({
                "user_id": None,
                "member_name": r["proxy_name"],
                "proxy_owner_id": owner_id,
                "proxy_owner_name": owner_name,
            })
        else:
            members.append({
                "user_id": r["user_id"],
                "member_name": r.get("first_name") or str(r["user_id"]),
                "proxy_owner_id": None,
                "proxy_owner_name": None,
            })
    return members


async def close_game(
    chat_id: int,
    subsidy: int,
    admin_uid: int,
    admin_name: str,
    rc_number: int = 0,
    target_rollcall_id: int | None = None,
) -> dict:
    """Financially close a game for a chat.

    Three modes:
    - target_rollcall_id given: close that specific ended-but-unsettled game
      directly (used by /settle_dues's picker, for reaching a game other than
      the latest one).
    - target_rollcall_id not given, active rollcall present: ends it first
      (streak/stats preserved), then closes.
    - target_rollcall_id not given, no active rollcall: closes the latest
      ended-but-not-closed rollcall from DB (back-compat default).

    Returns a dict with: rollcall_id, title, ground_cost, subsidy, per_head,
    remainder, in_count, members (list), fund_balance_after, announcement.

    Raises:
      duesNothingToClose      — nothing to close
      duesGameAlreadyClosed   — already financially closed
      parameterMissing        — event_fee not set / in_count 0
      incorrectParameter      — subsidy out of range
    """
    settings = get_dues_settings(chat_id)
    step = settings["dues_round_step"]

    # ── Resolve rollcall and IN list ─────────────────────────────────────────
    active_rollcalls = [] if target_rollcall_id is not None else manager.get_rollcalls(chat_id)
    rc_db_id: int | None = None
    title: str = ""
    ground_cost: int = 0
    collector_uid: int | None = None
    collector_name: str | None = None
    collector_paid_ground: int = 0
    collector_upi: str | None = None
    end_result: dict | None = None

    _active_rc_idx: int | None = None  # set when an active RC needs ending post-validation

    if target_rollcall_id is not None:
        # Same gate as every other by-id settle step: this group's, ended,
        # not cancelled, not settled, this season. A forged settle button
        # naming an OPEN rollcall would otherwise settle it without ending it.
        row = _unsettled_game_or_raise(chat_id, target_rollcall_id)
        rc_db_id = row["id"]
        title = game_name(chat_id, row.get("title"), rc_db_id)
        ground_cost = _parse_ground_cost(row.get("event_fee"), chat_id)
        collector_uid = row.get("collector_uid")
        collector_name = row.get("collector_name")
        collector_paid_ground = row.get("collector_paid_ground") or 0
        collector_upi = row.get("collector_upi")
        in_members = _in_list_from_db(rc_db_id)
    elif active_rollcalls:
        # Raise early if the requested rollcall slot doesn't exist (fix: was silently
        # falling back to idx=0 and closing the wrong game).
        if rc_number >= len(active_rollcalls):
            raise incorrectParameter(
                f"Rollcall ::{rc_number + 1} does not exist. "
                f"There {'is' if len(active_rollcalls) == 1 else 'are'} "
                f"{len(active_rollcalls)} active rollcall(s)."
            )
        rc = manager.get_rollcall(chat_id, rc_number)
        if rc is None:
            raise duesNothingToClose("No active rollcall found.")
        rc_db_id = getattr(rc, "id", None) or getattr(rc, "db_id", None)
        title = game_name(chat_id, rc.title, rc_db_id)
        ground_cost = _parse_ground_cost(rc.event_fee, chat_id)
        collector_uid = getattr(rc, "collector_uid", None)
        collector_name = getattr(rc, "collector_name", None)
        collector_paid_ground = getattr(rc, "collector_paid_ground", 0) or 0
        collector_upi = getattr(rc, "collector_upi", None)
        in_members = _in_list_from_active_rc(rc)
        _active_rc_idx = rc_number  # remember for after validation passes
    else:
        # No active rollcall — close latest ended one from DB
        row = db.get_latest_closeable_rollcall(chat_id)
        if row is None:
            raise duesNothingToClose(
                "No game to close. Start and end a rollcall first, or check if it was already closed."
            )
        rc_db_id = row["id"]
        title = game_name(chat_id, row.get("title"), rc_db_id)
        ground_cost = _parse_ground_cost(row.get("event_fee"), chat_id)
        collector_uid = row.get("collector_uid")
        collector_name = row.get("collector_name")
        collector_paid_ground = row.get("collector_paid_ground") or 0
        collector_upi = row.get("collector_upi")
        in_members = _in_list_from_db(rc_db_id)

    # ── ALL validation before any side effects ───────────────────────────────
    # end_rollcall is deferred until after this block so a validation failure
    # does not permanently end the rollcall with no financial record.

    if rc_db_id and db.get_game_closure(rc_db_id) is not None:
        raise duesGameAlreadyClosed(
            f"'{title}' has already been financially closed. "
            "Use /cancel_game_dues to reverse it first."
        )

    if ground_cost <= 0:
        raise parameterMissing(
            "Ground cost is not set or couldn't be read from the event fee. "
            "Run /ef <amount> on the rollcall before /settle_dues."
        )

    fund_balance = db.get_fund_balance(chat_id)
    # A fund can be overdrawn (log_expense / waive), and that must never stop
    # a game being settled: "no subsidy" is always available.
    max_subsidy = max(0, min(ground_cost, fund_balance))
    if subsidy < 0 or subsidy > max_subsidy:
        if fund_balance <= 0:
            raise incorrectParameter(
                f"The fund is at {_money.fmt(chat_id, fund_balance)}, so no subsidy is available — "
                "settle with subsidy 0."
            )
        raise incorrectParameter(
            f"Subsidy must be between 0 and {_money.fmt(chat_id, max_subsidy)} "
            f"(the smaller of ground cost {_money.fmt(chat_id, ground_cost)} and fund {_money.fmt(chat_id, fund_balance)})."
        )

    in_count = len(in_members)
    if in_count == 0:
        raise parameterMissing("No players were IN for this game — cannot split costs.")

    per_head, remainder = compute_shares(ground_cost, subsidy, in_count, step)

    # ── Collector rotation ───────────────────────────────────────────────────
    # When no collector was staged and /rotate_collector is on, auto-assign
    # the next real (Telegram) IN member in uid order, cycling.
    rotation_note = ""
    if not collector_uid and not collector_name:
        chat_row = db.get_or_create_chat(chat_id)
        if chat_row.get("collector_rotation"):
            pick = _next_rotation_collector(in_members, chat_row.get("last_collector_uid"))
            if pick:
                collector_uid, collector_name = pick
                collector_paid_ground = 0
                db.update_chat_settings(chat_id, last_collector_uid=collector_uid)
                rotation_note = " (rotation)"

    # ── End active rollcall NOW — all validation passed ──────────────────────
    end_result: dict | None = None
    if _active_rc_idx is not None:
        from services import rollcalls as _rc_svc
        end_result = await _rc_svc.end_rollcall(
            chat_id, _active_rc_idx, admin_uid, admin_name
        )

    # ── Collect all writes, then commit them in ONE transaction ──────────────
    # A game must never end up "closed" (game_closures row present) with some
    # of its dues/fund rows missing — see db.write_game_closure_batch.
    closure_kwargs = dict(
        chat_id=chat_id,
        rollcall_id=rc_db_id,
        title=title,
        ground_cost=ground_cost,
        in_count=in_count,
        subsidy=subsidy,
        per_head=per_head,
        rounding_step=step,
        remainder=remainder,
        closed_by_uid=admin_uid,
        closed_by_name=admin_name,
        collector_uid=collector_uid,
        collector_name=collector_name,
        collector_paid_ground=collector_paid_ground,
        collector_upi=collector_upi,
    )

    dues_entries: list[dict] = []

    # Per-member share entries
    for m in in_members:
        uid = m["user_id"]
        name = m["member_name"]
        owner_id = m.get("proxy_owner_id")
        owner_name = m.get("proxy_owner_name")

        if uid is not None:
            # Real user — keyed by user_id
            dues_entries.append(dict(
                chat_id=chat_id, rollcall_id=rc_db_id, user_id=uid, member_name=name,
                entry_type="share", amount=per_head, memo=None,
                created_by_uid=admin_uid, created_by_name=admin_name,
            ))
        else:
            # All proxies — name-keyed (user_id=None).
            # Owned proxy: memo references the responsible owner so the group
            # knows who to follow up with; they settle privately.
            if owner_id is not None:
                # Format "owner:{uid}:{name}" lets get_proxy_owner_uid parse uid reliably.
                memo = f"owner:{owner_id}:{owner_name or ''}"
            else:
                memo = None
            dues_entries.append(dict(
                chat_id=chat_id, rollcall_id=rc_db_id, user_id=None, member_name=name,
                entry_type="share", amount=per_head, memo=memo,
                created_by_uid=admin_uid, created_by_name=admin_name,
            ))

    # Collector reimbursement (if they fronted ground cost): credit them so
    # net = per_head − ground_cost. Reconciled against what the ledger already
    # holds for this game rather than appended blindly — the paid flag
    # survives /cancel_game_dues on the rollcalls row, and a pre-fix cancel
    # never reversed the credit, so a blind append on re-close paid twice.
    dues_entries.extend(_reimbursement_deltas(
        chat_id, rc_db_id, ground_cost,
        collector_uid, collector_name, bool(collector_paid_ground),
        f"cancelled: {title}", admin_uid, admin_name,
    ))
    if rc_db_id:       # settled again after a reversal: money already handed over
        dues_entries.extend(_received_deltas(
            chat_id, rc_db_id, collector_uid, collector_name, bool(collector_paid_ground),
            admin_uid, admin_name))

    fund_transactions: list[dict] = []
    if subsidy > 0:
        fund_transactions.append(dict(
            chat_id=chat_id, rollcall_id=rc_db_id, txn_type="subsidy", amount=-subsidy,
            description=f"subsidy for '{title}'",
            created_by_uid=admin_uid, created_by_name=admin_name,
        ))
    if remainder > 0:
        fund_transactions.append(dict(
            chat_id=chat_id, rollcall_id=rc_db_id, txn_type="rounding", amount=remainder,
            description=f"rounding remainder from '{title}'",
            created_by_uid=admin_uid, created_by_name=admin_name,
        ))

    closure_id = db.write_game_closure_batch(closure_kwargs, dues_entries, fund_transactions)

    db.log_admin_action(chat_id, admin_uid, admin_name, "close_game", target_name=title)
    if rc_db_id:
        from services import players
        players.forgive(chat_id, rc_db_id)

    game_upi = collector_upi or settings.get("upi_vpa")
    announcement = closed_text(chat_id, closure_kwargs, rotation_note)

    fund_balance_after = db.get_fund_balance(chat_id)

    return {
        "rollcall_id": rc_db_id,
        "closure_id": closure_id,
        "title": title,
        "ground_cost": ground_cost,
        "subsidy": subsidy,
        "per_head": per_head,
        "remainder": remainder,
        "in_count": in_count,
        "members": in_members,
        "fund_balance_after": fund_balance_after,
        "end_result": end_result,
        "announcement": announcement,
        "upi_vpa": game_upi,
    }


def closed_text(chat_id: int, c: dict, rotation_note: str = "") -> str:
    """The post for a settled game, from its closure: the sums and where each
    part is paid. Named with its title and day (game_on). Built from the row, so
    the post can be redrawn after a restart (payment_panel) and still say the same."""
    m = _money.fmt
    if not c.get("in_count"):
        return (f"🗑 *{_esc_md(game_on(chat_id, c.get('title'), c.get('rollcall_id')))}* closed with no players"
                " — no dues recorded.")
    lines = [f"📊 Game closed: *{_esc_md(game_on(chat_id, c.get('title'), c.get('rollcall_id')))}*",
             f"🏟 Ground: {m(chat_id, c['ground_cost'])}"]
    if c.get("subsidy"):
        lines.append(f"💰 From {FUND}: {m(chat_id, c['subsidy'])}")
    lines.append(f"👥 Players: {c['in_count']}  |  Per head: {m(chat_id, c['per_head'])}")
    from services import players
    came = list(players.added(c["rollcall_id"]).values()) if c.get("rollcall_id") else []
    if came:
        lines.append(f"➕ Also played: {', '.join(_esc_md(n) for n in came)}")
    if c.get("remainder"):
        lines.append(f"🏦 Rounding → {FUND}: +{m(chat_id, c['remainder'])}")
    if c.get("collector_name"):
        lines.append(f"📦 Collector: {_esc_md(collector_label(chat_id, c))}{rotation_note}")
    to = game_addresses(chat_id, c)
    if to["game"]:
        lines.append(f"💳 Pay {m(chat_id, c['per_head'])} game fee to: `{to['game']}`")
    treasury = get_dues_settings(chat_id).get("treasury_upi")
    if treasury and treasury != to["game"]:
        lines.append(f"🏦 Penalties → {FUND}: `{treasury}`")
    lines.append(f"👤 Closed by {_esc_md(c.get('closed_by_name') or 'an admin')}")
    return "\n".join(lines)


def close_empty_game(
    chat_id: int,
    rollcall_id: int,
    admin_uid: int,
    admin_name: str,
) -> dict:
    """Dismiss a 0-IN-user game from the unsettled queue without a financial
    split — there's nothing to divide. Writes a zero-value game_closures row
    (no dues_entries, nothing to reverse later) so /settle_dues stops
    surfacing it.

    Raises duesGameAlreadyClosed if it was somehow already closed.
    """
    row = db.get_rollcall(rollcall_id)
    if row is None or row.get("chat_id") != chat_id:
        raise duesNothingToClose("That game was not found for this group.")
    if db.get_game_closure(rollcall_id) is not None:
        raise duesGameAlreadyClosed(f"'{row.get('title') or rollcall_id}' has already been closed.")
    # Only a game nobody played: closing one WITH players at zero would let
    # every one of them off (a forged 🗑 button, or players added since).
    if row.get("is_active"):
        raise incorrectParameter("That game is still open — end it first.")
    if db.get_rollcall_in_users(rollcall_id):
        raise incorrectParameter("Players were IN for this game — settle it instead.")

    title = game_name(chat_id, row.get("title"), rollcall_id)
    db.create_game_closure(
        chat_id=chat_id,
        rollcall_id=rollcall_id,
        title=title,
        ground_cost=0,
        in_count=0,
        subsidy=0,
        per_head=0,
        rounding_step=get_dues_settings(chat_id)["dues_round_step"],
        remainder=0,
        closed_by_uid=admin_uid,
        closed_by_name=admin_name,
    )
    db.log_admin_action(chat_id, admin_uid, admin_name, "close_empty_game", target_name=title)

    return {
        "rollcall_id": rollcall_id,
        "title": title,
        "announcement": f"🗑 *{_esc_md(game_on(chat_id, row.get('title'), rollcall_id))}* closed with no players — no dues recorded.",
    }


# ── Reads ─────────────────────────────────────────────────────────────────────

def my_dues(chat_id: int, user_id: int) -> dict:
    """Return this user's outstanding balance and recent ledger lines."""
    balance = db.get_dues_balance(chat_id, user_id=user_id)
    entries = db.get_dues_entries(chat_id, user_id=user_id, limit=10)
    return {"balance": balance, "entries": entries}


def all_dues(chat_id: int, nonzero_only: bool = True) -> dict:
    """Return per-member balances for the group."""
    balances = db.get_all_dues_balances(chat_id, nonzero_only=nonzero_only)
    return {"balances": balances}


def fund_summary(chat_id: int) -> dict:
    """Return current fund balance."""
    balance = db.get_fund_balance(chat_id)
    return {"fund_balance": balance}


def dues_snapshot(chat_id: int) -> dict:
    """Build a human-readable snapshot of current dues state for the group.

    Returns:
        text        — formatted Markdown message ready to post
        balances    — raw list for programmatic use
        fund_balance — current fund balance
    """
    import datetime as _dt
    balances = db.get_all_dues_balances(chat_id, nonzero_only=False)
    fund_balance = db.get_fund_balance(chat_id)
    last_closure = db.get_nth_game_closure(chat_id, 0)

    owed   = [b for b in balances if b["balance"] > 0]
    credit = [b for b in balances if b["balance"] < 0]
    settled = [b for b in balances if b["balance"] == 0]

    now_str = _dt.datetime.now(_dt.UTC).strftime("%d %b %Y %H:%M") + " UTC"
    lines = [f"📊 *Dues Snapshot — {now_str}*"]

    if last_closure:
        closed_at = (last_closure.get("created_at") or "")[:10]
        lines.append(
            f"\n🏏 Last game: *{_esc_md(last_closure['title'])}*"
            f" ({closed_at}) · {_money.fmt(chat_id, last_closure['per_head'])}/head"
            f" · {last_closure['in_count']} players"
        )

    if owed:
        lines.append("\n💰 *Outstanding:*")
        for b in sorted(owed, key=lambda x: -x["balance"]):
            lines.append(f"  {_esc_md(b.get('label') or b['member_name'])}  {_money.fmt(chat_id, b['balance'])}")
    else:
        lines.append("\n✅ No outstanding balances")

    if credit:
        lines.append("\n🟢 *Credits:*")
        for b in credit:
            lines.append(f"  {_esc_md(b.get('label') or b['member_name'])}  −{_money.fmt(chat_id, abs(b['balance']))}")

    if settled:
        names = ", ".join(_esc_md(b.get("label") or b["member_name"]) for b in settled[:8])
        extra = f" (+{len(settled) - 8} more)" if len(settled) > 8 else ""
        lines.append(f"\n✔ Settled: {names}{extra}")

    lines.append(f"\n🏦 *{FUND}: {_money.fmt(chat_id, fund_balance)}*")

    return {
        "text": "\n".join(lines),
        "balances": balances,
        "fund_balance": fund_balance,
    }


def dues_export_csv(chat_id: int) -> str:
    """Build a CSV string of all member balances — for file export.

    Columns: name, user_id, balance, status, last_entry_type,
    last_entry_date, last_amount, currency
    status = 'owed' | 'credit' | 'settled'. Amounts are written in whole
    currency units with the currency's decimals ("12.50" for USD, "300" for
    INR) — a spreadsheet must not read 1250 cents as 1250 dollars.
    """
    import io, csv as _csv
    balances = db.get_all_dues_balances(chat_id, nonzero_only=False)
    last_entries = {}
    for b in balances:
        uid = b.get("user_id")
        name = b.get("member_name", "")
        rows = db.get_dues_entries(
            chat_id,
            user_id=uid if uid else None,
            member_name=name if not uid else None,
            limit=1,
        )
        # Keyed by (user_id, name) — a bare name key would collide (and
        # silently overwrite) whenever a real user and a proxy, or two real
        # users, share a display name; get_all_dues_balances itself groups
        # on this same composite identity.
        last_entries[(uid, name)] = rows[0] if rows else {}

    buf = io.StringIO()
    writer = _csv.writer(buf)
    writer.writerow(["name", "user_id", "balance", "status",
                     "last_entry_type", "last_entry_date", "last_amount", "currency"])
    code = _money.currency_of(chat_id)
    for b in sorted(balances, key=lambda x: -x["balance"]):
        bal = b["balance"]
        status = "owed" if bal > 0 else ("credit" if bal < 0 else "settled")
        le = last_entries.get((b.get("user_id"), b["member_name"]), {})
        writer.writerow([csv_cell(v) for v in (
            b.get("label") or b["member_name"],
            b.get("user_id") or "",
            _money.as_number(chat_id, bal),
            status,
            le.get("entry_type", ""),
            (le.get("created_at") or "")[:10],
            _money.as_number(chat_id, le["amount"]) if le.get("amount") not in (None, "") else "",
            code,
        )])
    return buf.getvalue()


def fund_history(chat_id: int, limit: int = 15, offset: int = 0) -> dict:
    """Return paginated fund transaction history."""
    txns = db.get_fund_transactions(chat_id, limit=limit, offset=offset)
    total = db.count_fund_transactions(chat_id)
    return {"transactions": txns, "total": total, "limit": limit, "offset": offset}


_STATEMENT_LINES = 8     # expenses and top-ups named one by one; the rest in one line


def last_month(chat_id: int, now=None) -> tuple[str, str, str]:
    """(from, to, "December 2026"): the last full month in the group's time
    zone, its bounds in UTC as the ledger is asked."""
    from datetime import date, datetime, timedelta, timezone
    from services import review
    tz = review._group_tz(chat_id)
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    first = date(now.year, now.month, 1)
    before = (first - timedelta(days=1)).replace(day=1)

    def utc(d) -> str:
        return tz.localize(datetime(d.year, d.month, d.day)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return utc(before), utc(first), before.strftime("%B %Y")


def fund_statement(chat_id: int, start_utc: str, end_utc: str) -> dict:
    """What moved the fund in a period, by what it was for: {opening, closing,
    in: [(label, amount)], out: [...], count}. A fine taken off again, or a game
    settled twice, is not money in and out: each kind shows what is left of it.
    opening + in - out = closing."""
    with db.transaction():          # one moment, so an entry can't land between the reads
        txns = db.get_fund_transactions_between(chat_id, start_utc, end_utc)
        opening = sum(t["amount"] for t in db.get_fund_transactions_between(chat_id, "0000-01-01 00:00:00", start_utc))
        later = sum(t["amount"] for t in db.get_fund_transactions_between(chat_id, end_utc, "9999-12-31 00:00:00"))
        balance = db.get_fund_balance(chat_id)
    closing = opening + sum(t["amount"] for t in txns)
    kinds, games, own, fines = {}, {}, [], 0
    for t in txns:
        kind, n, what = t["txn_type"], t["amount"], (t.get("description") or "").strip()
        if kind in ("expense", "topup"):
            own.append((what[:60] or ("Expense" if n < 0 else "Money added"), n))
        elif kind in ("rounding", "remainder", "subsidy") or what.startswith("cancellation reversal"):
            games[t["rollcall_id"]] = games.get(t["rollcall_id"], 0) + n
        else:
            k = ("fines" if kind == "penalty" else "Waived" if what.startswith("waiver:")
                 else "Players added after settling" if what.startswith("ad-hoc:")
                 else "New season: fund set to zero" if what.startswith("Season reset") else "Corrections")
            kinds[k] = kinds.get(k, 0) + n
            fines += (1 if n > 0 else -1) if k == "fines" else 0
    lines = []
    if kinds.get("fines"):
        n = kinds.pop("fines")
        lines.append((f"Fines ({fines})" if n > 0 and fines > 0 else "Fines" if n > 0 else "Fines taken off", n))
    kinds.pop("fines", None)
    lines += [("Left over from rounding", sum(n for n in games.values() if n > 0)),
              ("Paid towards games", sum(n for n in games.values() if n < 0)), *kinds.items()]
    for sign in (1, -1):
        mine = [x for x in own if x[1] * sign > 0]
        rest = mine[_STATEMENT_LINES:]
        lines += mine[:_STATEMENT_LINES] + [(f"{len(rest)} more", sum(n for _, n in rest))] * bool(rest)
    if closing + later != balance or opening + sum(n for _, n in lines) != closing:
        raise RuntimeError(f"fund statement of {chat_id} doesn't add up to the fund")      # say nothing, never a wrong sum
    return {"opening": opening, "closing": closing, "count": len(txns),
            "in": [x for x in lines if x[1] > 0], "out": [(k, -n) for k, n in lines if n < 0]}


def fund_statement_text(chat_id: int, start_utc: str, end_utc: str, label: str) -> str:
    """The month's statement as posted and as the web shows it (plain text);
    "" when nothing moved."""
    s = fund_statement(chat_id, start_utc, end_utc)
    if not s["count"]:
        return ""

    def fmt(n: int) -> str:
        return _money.fmt(chat_id, n)
    out = [f"🏦 {FUND} — {label}", "", f"Start of month: {fmt(s['opening'])}"]
    for head, rows in (("⬆️ Money in", s["in"]), ("⬇️ Money out", s["out"])):
        out += ["", f"{head}: {fmt(sum(n for _, n in rows))}", *(f"  • {k}: {fmt(n)}" for k, n in rows)]
    out += ["", f"💰 End of month: {fmt(s['closing'])}"]
    if any(k.startswith("Fines (") or k == "Fines" for k, _ in s["in"]):
        out += ["", "Fines count from the day they are given, paid or not."]
    return "\n".join(out)


# ── Penalty tiers (user-defined, n tiers) ────────────────────────────────────

def seed_default_penalty_tiers(chat_id: int) -> None:
    """Seed default penalty tiers if none exist yet (called on /enable_dues)."""
    if db.get_penalty_tiers(chat_id):
        return  # already configured — don't overwrite on re-enable
    #  name          amount  description           mins_threshold  is_ditch
    for name, amount, desc, mins, ditch in [
        ("late_short", 50,  "under 15 min late",  1,    False),
        ("late_long",  100, "15+ min late",        15,   False),
        ("ditch",      200, "no-show / absent",    None, True),
    ]:
        # Rupee sizes, scaled to the group's currency (₹50 → $5 — money.typical).
        db.upsert_penalty_tier(chat_id, name, _money.typical(chat_id, amount), desc, mins, ditch)


def add_penalty_tier(
    chat_id: int,
    name: str,
    amount: int,
    description: str,
    admin_uid: int,
    admin_name: str,
    late_minutes_threshold: int | None = None,
    is_ditch: bool = False,
) -> dict:
    """Add or update a named penalty tier.

    late_minutes_threshold — minimum minutes late to auto-select this tier
    via /mark_late.  None means the tier is manual-only.
    is_ditch — marks this as the no-show tier used by /mark_ditch.
    """
    name = name.strip().lower()
    if not name:
        raise parameterMissing("Tier name cannot be empty.")
    if len(name) > 40:
        raise incorrectParameter("Tier name must be 40 characters or fewer.")
    if amount <= 0:
        raise incorrectParameter("Penalty amount must be more than zero.")
    if late_minutes_threshold is not None and late_minutes_threshold < 1:
        raise incorrectParameter("mins threshold must be at least 1.")
    # Changing the amount keeps what isn't mentioned: the no-show tier stays
    # the no-show tier (the web sends only amount and description).
    existing = db.get_penalty_tier(chat_id, name)
    if existing:
        description = description or existing.get("description") or ""
        if late_minutes_threshold is None:
            late_minutes_threshold = existing.get("late_minutes_threshold")
        is_ditch = is_ditch or bool(existing.get("is_ditch"))
    db.upsert_penalty_tier(chat_id, name, amount, description or None,
                           late_minutes_threshold, is_ditch)
    db.log_admin_action(chat_id, admin_uid, admin_name, "add_penalty_tier",
                        details=f"{name}={_money.fmt(chat_id, amount)}")

    parts = [f"⚙️ Penalty tier *{_esc_md(name)}*: {_money.fmt(chat_id, amount)}"]
    if description:
        parts.append(f"— {_esc_md(description)}")
    if late_minutes_threshold is not None:
        parts.append(f"(auto: ≥{late_minutes_threshold} min late)")
    if is_ditch:
        parts.append("(ditch tier)")
    return {"name": name, "amount": amount, "announcement": " ".join(parts)}


def remove_penalty_tier(
    chat_id: int,
    name: str,
    admin_uid: int,
    admin_name: str,
) -> dict:
    """Remove a penalty tier by name."""
    name = name.strip().lower()
    deleted = db.delete_penalty_tier(chat_id, name)
    if not deleted:
        raise incorrectParameter(
            f"Tier '{name}' not found. Use /penalties to see defined tiers."
        )
    db.log_admin_action(chat_id, admin_uid, admin_name, "remove_penalty_tier", details=name)
    return {"name": name, "announcement": f"🗑 Penalty tier *{_esc_md(name)}* removed."}


def list_unsettled_games(chat_id: int) -> dict:
    """All ended-but-not-financially-closed games for a chat, newest first.

    Used by /settle_dues to show a picker instead of only ever reaching the
    single latest one (db.get_latest_closeable_rollcall's old LIMIT-1 blind
    spot for older missed games)."""
    games = db.get_unsettled_rollcalls(chat_id)
    return {"games": [{**g, "title": game_name(chat_id, g.get("title"), g["id"])} for g in games]}


def list_penalty_tiers(chat_id: int) -> dict:
    """Return all penalty tiers as a formatted announcement."""
    tiers = db.get_penalty_tiers(chat_id)
    if not tiers:
        lines = ["No penalty tiers defined. Use /add_penalty to create one."]
    else:
        lines = ["📋 *Penalty tiers:*"]
        for t in tiers:
            desc = f" — {_esc_md(t['description'])}" if t.get("description") else ""
            lines.append(f"  • *{_esc_md(t['name'])}*: {_money.fmt(chat_id, t['amount'])}{desc}")
        lines.append("\nUse: /mark\\_penalty <tier> <name>")
    return {"tiers": tiers, "announcement": "\n".join(lines)}


def stamp_dues_epoch(chat_id: int) -> str:
    """Stamp 'dues history starts now' on the chat (format matches
    rollcalls.ended_at = CURRENT_TIMESTAMP so the two compare correctly).
    Called on enable-from-disabled and on /new_season — games ended before
    the stamp never surface as unsettled (see db._dues_epoch_clause)."""
    from datetime import datetime, timezone
    epoch = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    db.update_chat_settings(chat_id, dues_epoch=epoch)
    return epoch


def enable(chat_id: int) -> bool:
    """Turn dues on — /enable_dues and the web switch. Off → on starts dues
    history NOW: games that ended before (never tracked, or played while dues
    was off) must not surface as "unsettled", or settling one would charge
    people for a game the group handled outside the system. Turning on what is
    already on doesn't restamp. Returns whether it was off."""
    row = db.get_or_create_chat(chat_id)
    was_off = not row.get("dues_enabled")
    with db.transaction():
        if was_off and not row.get("dues_epoch"):       # first time ever: the weekly reminder comes on
            db.update_chat_settings(chat_id, dues_weekly_nudge=1)
        db.update_chat_settings(chat_id, dues_enabled=1)
        if was_off:
            stamp_dues_epoch(chat_id)
    seed_default_penalty_tiers(chat_id)
    return was_off


def new_season_preview(chat_id: int) -> dict:
    """What /new_season would do, without writing anything — feeds the
    confirm card. Raises if unsettled games block the reset."""
    unsettled = db.get_unsettled_rollcalls(chat_id)
    if unsettled:
        titles = ", ".join((g.get("title") or f"#{g['id']}") for g in unsettled[:5])
        raise incorrectParameter(
            f"{len(unsettled)} game{'s are' if len(unsettled) != 1 else ' is'} still unsettled "
            f"({titles}) — settle or cancel them first, then run /new_season again."
        )
    balances = db.get_all_dues_balances(chat_id, nonzero_only=True)
    owed = sum(b["balance"] for b in balances if b["balance"] > 0)
    credit = sum(-b["balance"] for b in balances if b["balance"] < 0)
    return {
        "balances": balances,
        "members": len(balances),
        "owed_total": owed,
        "credit_total": credit,
        "fund_balance": fund_summary(chat_id)["fund_balance"],
    }


@db.atomic
def new_season(chat_id: int, zero_fund: bool, admin_uid: int, admin_name: str) -> dict:
    """Close the season: zero every member balance with compensating
    'adjustment' entries and optionally zero the fund. NEVER deletes — the
    append-only ledger invariant holds and every zeroing is announced, so the
    chat history remains the reconstruction source. Stamps a fresh dues epoch
    so the new season starts clean."""
    preview = new_season_preview(chat_id)  # re-checks the unsettled guard

    for b in preview["balances"]:
        db.add_dues_entry(
            chat_id, None, b.get("user_id"), b.get("member_name") or "?",
            "adjustment", -b["balance"],
            _SEASON_RESET,
            admin_uid, admin_name,
        )

    fund_action = "carried forward"
    if zero_fund and preview["fund_balance"] != 0:
        db.add_fund_transaction(
            chat_id, None, "adjustment", -preview["fund_balance"],
            "Season reset — fund zeroed", admin_uid, admin_name,
        )
        fund_action = "zeroed"
    elif zero_fund:
        fund_action = "zeroed"

    stamp_dues_epoch(chat_id)
    db.log_admin_action(chat_id, admin_uid, admin_name, "new_season",
                        details=f"fund {fund_action}")

    lines = [
        "🏁 *Season closed!*",
        "",
        f"• {preview['members']} balance{'s' if preview['members'] != 1 else ''} cleared",
    ]
    if preview["owed_total"]:
        lines.append(f"• {_money.fmt(chat_id, preview['owed_total'])} outstanding forgiven")
    if preview["credit_total"]:
        lines.append(f"• {_money.fmt(chat_id, preview['credit_total'])} in credits cleared")
    lines.append(f"• Fund {_money.fmt(chat_id, preview['fund_balance'])} {fund_action}"
                 if not (zero_fund and preview['fund_balance'] == 0)
                 else "• Fund already empty")
    lines += ["", f"Everyone starts the new season at {_money.fmt(chat_id, 0)}. (by {_esc_md(admin_name)})"]
    return {
        "announcement": "\n".join(lines),
        "members_cleared": preview["members"],
        "owed_forgiven": preview["owed_total"],
        "fund_action": fund_action,
    }


@db.atomic
def mark_penalty(
    chat_id: int,
    tier_name: str,
    token: str,
    admin_uid: int,
    admin_name: str,
    rollcall_id: int | None = None,
    known_identity: int | str | None = None,
) -> dict:
    """Assess a named penalty tier against a member.

    Writes a dues entry (entry_type='penalty', memo=tier_name) and a fund
    penalty transaction.

    known_identity — bypasses name resolution when the caller already knows
    the concrete identity (int user_id or str proxy_name), e.g. the penalty
    panel picks players straight from a rollcall's IN list. Without this,
    _resolve_member can't find a proxy being penalized for the first time —
    it only matches proxy names that already have prior ledger history, and
    penalty marking now happens *before* that first game-share entry exists
    (it's applied ahead of the financial close in the /settle_dues flow).
    """
    tier = db.get_penalty_tier(chat_id, tier_name)
    if tier is None:
        raise incorrectParameter(
            f"Penalty tier '{tier_name}' not found. Use /penalties to see defined tiers."
        )
    if known_identity is not None:
        if isinstance(known_identity, int):
            member = _canonicalize_member(chat_id, known_identity, token)
        else:
            member = _canonicalize_member(chat_id, None, known_identity)
    else:
        all_names = _known_proxy_names(chat_id)
        member = _resolve_member(chat_id, token, dues_names=all_names)
    amount = tier["amount"]
    display_name = tier["name"]

    db.add_dues_entry(
        chat_id, rollcall_id, member["user_id"], member["member_name"],
        "penalty", amount,
        display_name, admin_uid, admin_name,
    )
    db.add_fund_transaction(
        chat_id, rollcall_id, "penalty", amount,
        f"{member['member_name']} — {display_name}", admin_uid, admin_name,
    )
    db.log_admin_action(chat_id, admin_uid, admin_name, "mark_penalty",
                        target_name=member["member_name"], details=f"{display_name} {_money.fmt(chat_id, amount)}")

    desc = tier.get("description") or display_name
    _chat_row = db.get_or_create_chat(chat_id)
    treasury_upi = _chat_row.get("treasury_upi") or _chat_row.get("upi_vpa")
    upi_line = f"\n💳 Pay to: `{treasury_upi}`" if treasury_upi else ""
    return {
        "member_name": member["member_name"],
        "user_id": member["user_id"],
        "tier_name": display_name,
        "amount": amount,
        "announcement": f"⚠️ Penalty ({_esc_md(display_name)}): {_esc_md(name_of(chat_id, member))} → {_money.fmt(chat_id, amount)}  _{_esc_md(desc)}_{upi_line}",
    }


def mark_late(
    chat_id: int,
    token: str,
    minutes: int,
    admin_uid: int,
    admin_name: str,
    rollcall_id: int | None = None,
) -> dict:
    """Assess a late penalty by how many minutes late the player was.

    Picks the tier with the highest late_minutes_threshold that is ≤ minutes.
    The group configures tiers and thresholds via /add_penalty mins:<N>.
    """
    if minutes < 1:
        raise incorrectParameter("Minutes must be at least 1.")
    tier = db.get_tier_for_minutes(chat_id, minutes)
    if tier is None:
        raise incorrectParameter(_no_tier_nudge(chat_id, f"No late tier covers {minutes} min late.",
                                                "mins:<threshold>",
                                                "/add_penalty late15 50 mins:15"))
    return mark_penalty(chat_id, tier["name"], token, admin_uid, admin_name, rollcall_id)


def _no_tier_nudge(chat_id: int, problem: str, flag_hint: str, example: str) -> str:
    """Guided error for /mark_late and /mark_ditch when tier lookup fails —
    a first-time admin who never ran /add_penalty gets setup steps, while a
    group with tiers gets shown what it has so the gap is obvious."""
    tiers = db.get_penalty_tiers(chat_id)
    if not tiers:
        return (
            f"{problem}\n\n"
            "This group has no penalty tiers yet — set them up once:\n"
            f"  {example}\n"
            "  /add_penalty ditch 100 ditch No-show\n"
            "Then /penalties shows them, and marking works from then on."
        )
    lines = [f"{problem}\n\nExisting tiers:"]
    for t in tiers:
        extra = ""
        if t.get("late_minutes_threshold"):
            extra = f" (mins:{t['late_minutes_threshold']})"
        elif t.get("is_ditch"):
            extra = " (ditch)"
        lines.append(f"  • {t['name']}: {_money.fmt(chat_id, t['amount'])}{extra}")
    lines.append(f"\nAdd the missing one: /add_penalty <name> <amount> {flag_hint}")
    return "\n".join(lines)


def mark_ditch(
    chat_id: int,
    token: str,
    admin_uid: int,
    admin_name: str,
    rollcall_id: int | None = None,
) -> dict:
    """Assess the ditch (no-show) penalty for a player.

    Uses whichever tier is flagged is_ditch=1 for this group.
    Configure with: /add_penalty <name> <amount> ditch <description>
    """
    tier = db.get_ditch_tier(chat_id)
    if tier is None:
        raise incorrectParameter(_no_tier_nudge(chat_id, "No ditch tier configured.",
                                                "ditch <description>",
                                                "/add_penalty ditch 100 ditch No-show"))
    return mark_penalty(chat_id, tier["name"], token, admin_uid, admin_name, rollcall_id)


@db.atomic
def waive(
    chat_id: int,
    token: str,
    amount: int,
    reason: str,
    admin_uid: int,
    admin_name: str,
    rollcall_id: int | None = None,
    known_identity: int | str | None = None,
) -> dict:
    """Waive (forgive) part or all of a member's dues.

    Writes compensating negative dues entry and fund adjustment.
    Originals are never modified — append-only invariant.
    """
    if amount <= 0:
        raise incorrectParameter("Waive amount must be positive.")
    member = _member_for(chat_id, token, known_identity)
    # Forgiving more than is owed would leave a credit and take it from the fund.
    _refuse_too_much(chat_id, member, _owed(chat_id, member), amount)

    db.add_dues_entry(
        chat_id, rollcall_id, member["user_id"], member["member_name"],
        "waiver", -amount,
        reason or "admin waiver", admin_uid, admin_name,
    )
    db.add_fund_transaction(
        chat_id, rollcall_id, "adjustment", -amount,
        f"waiver: {member['member_name']} — {reason or 'admin'}", admin_uid, admin_name,
    )
    db.log_admin_action(chat_id, admin_uid, admin_name, "waive",
                        target_name=member["member_name"], details=f"{_money.fmt(chat_id, amount)}")

    return {
        "member_name": member["member_name"],
        "user_id": member["user_id"],
        "amount": amount,
        "reason": reason,
        "announcement": f"🕊 Waived {_money.fmt(chat_id, amount)} for {_esc_md(name_of(chat_id, member))}: {_esc_md(reason or '')}".strip(),
    }


# ── Payments & collector ──────────────────────────────────────────────────────

def _next_rotation_collector(in_members: list, last_uid) -> tuple | None:
    """Pick the next real-user collector in ascending-uid order, cycling.

    Deterministic regardless of vote order; proxies are never picked (they
    can't receive payments). Returns (uid, name) or None if no real users.
    """
    real = sorted(
        ((m["user_id"], m["member_name"]) for m in in_members if m.get("user_id")),
        key=lambda x: x[0],
    )
    if not real:
        return None
    if last_uid:
        for uid, name in real:
            if uid > last_uid:
                return uid, name
    return real[0]


def set_collector(
    chat_id: int,
    token: str,
    paid_ground: bool | None,
    admin_uid: int,
    admin_name: str,
    rc_number: int = 0,
    collector_upi: str | None = None,
    rollcall_id: int | None = None,
    known_identity: int | None = None,
) -> dict:
    """Designate a collector for the current or most-recent game — or, with
    rollcall_id, for exactly that game (open, ended-unsettled or closed),
    which is what the settle cards use so a pick never lands on another game.

    Pre-close (active RC): persists to rollcalls table columns.
    Post-close: updates game_closures collector metadata (and the rollcalls
    row, so a cancel + re-close keeps it) AND reconciles the ledger: the
    "fronted ground cost" credit is written when the collector becomes a
    paying one, and withdrawn from whoever held it when it moves or is unset.
    Netted against the game's existing reimbursement rows, so repeating the
    command writes nothing.
    collector_upi is optional — if provided it overrides the group UPI in the
    close announcement so game fees are routed to this collector directly.
    paid_ground=None keeps the current paid flag when re-setting the same
    collector (e.g. only attaching a UPI), and means "not paid" for a new one.
    collector_upi=None likewise keeps the same collector's address and drops
    it for a new one — the game's fees must never go to the previous
    collector's UPI. "" removes it (pay the group's address).
    """
    member = _member_for(chat_id, token, int(known_identity) if known_identity is not None else None)
    uid = member["user_id"]
    name = member["member_name"]
    if uid is None:
        raise incorrectParameter("Collector must be a real (Telegram) user, not a proxy.")

    def _paid_flag(current_uid, current_flag) -> int:
        if paid_ground is None:
            return 1 if (current_uid == uid and current_flag) else 0
        return 1 if paid_ground else 0

    def _upi_after(current_uid, current_upi):
        if collector_upi is not None:
            return collector_upi or None
        return current_upi if current_uid == uid else None

    credit_note = ""
    target_row = None
    target_closure = None
    if rollcall_id is not None:
        target_row = db.get_rollcall_in_chat(rollcall_id, chat_id)
        if target_row is None:
            raise duesNothingToClose("That game was not found for this group.")
        target_closure = db.get_game_closure(rollcall_id)
    active = [] if rollcall_id is not None else manager.get_rollcalls(chat_id)
    if target_row is not None and target_closure is None:
        # An open or ended-but-unsettled game: stage it on the row; close_game
        # reads it from there (and from memory for an open one).
        paid_flag = _paid_flag(target_row.get("collector_uid"),
                               target_row.get("collector_paid_ground"))
        upi = _upi_after(target_row.get("collector_uid"), target_row.get("collector_upi"))
        db.update_rollcall(rollcall_id,
                           collector_uid=uid, collector_name=name,
                           collector_paid_ground=paid_flag, collector_upi=upi)
        for rc in manager.get_rollcalls(chat_id) or []:
            if (getattr(rc, "id", None) or getattr(rc, "db_id", None)) == rollcall_id:
                try:
                    rc.collector_uid, rc.collector_name = uid, name
                    rc.collector_paid_ground = paid_flag
                    rc.collector_upi = upi
                except Exception:
                    pass
        source = "game"
    elif active:
        if rc_number >= len(active):
            raise incorrectParameter(f"Rollcall ::{rc_number + 1} does not exist.")
        rc = active[rc_number]
        paid_flag = _paid_flag(getattr(rc, "collector_uid", None),
                               getattr(rc, "collector_paid_ground", 0))
        upi = _upi_after(getattr(rc, "collector_uid", None), getattr(rc, "collector_upi", None))
        rc_db_id = getattr(rc, "id", None) or getattr(rc, "db_id", None)
        if rc_db_id:
            db.update_rollcall(rc_db_id,
                               collector_uid=uid, collector_name=name,
                               collector_paid_ground=paid_flag, collector_upi=upi)
        # Update in-memory object too so close_game picks it up without DB re-fetch
        try:
            rc.collector_uid = uid
            rc.collector_name = name
            rc.collector_paid_ground = paid_flag
            rc.collector_upi = upi
        except Exception:
            pass
        source = "active rollcall"
    else:
        # Post-close: update the named game's closure, else the latest
        closure = target_closure or db.get_latest_game_closure(chat_id)
        if closure is None:
            raise duesNothingToClose("No active rollcall or closed game to assign a collector to.")
        _refuse_past_season(chat_id, closure)
        paid_flag = _paid_flag(closure.get("collector_uid"), closure.get("collector_paid_ground"))
        rc_id = closure["rollcall_id"]
        deltas = _reimbursement_deltas(
            chat_id, rc_id, closure.get("ground_cost") or 0, uid, name, bool(paid_flag),
            f"collector changed — ground-cost credit withdrawn ({closure.get('title') or 'last game'})",
            admin_uid, admin_name,
        )
        upi = _upi_after(closure.get("collector_uid"), closure.get("collector_upi"))
        with db.transaction():
            _write_entries(deltas)
            _write_entries(_received_deltas(chat_id, rc_id, uid, name, bool(paid_flag), admin_uid, admin_name))
            db.update_game_closure_collector(
                rc_id, uid, name,
                collector_paid_ground=paid_flag,
                collector_upi=upi or "",
            )
            db.update_rollcall(rc_id,
                               collector_uid=uid, collector_name=name,
                               collector_paid_ground=paid_flag, collector_upi=upi)
        source = "last game closure"
        for d in deltas:
            if d["amount"] < 0:
                credit_note += f"\n💸 {_esc_md(name_of(chat_id, d))} credited {_money.fmt(chat_id, -d['amount'])} for the ground"
            else:
                credit_note += (f"\n↩️ {_esc_md(name_of(chat_id, d))}'s {_money.fmt(chat_id, d['amount'])} "
                                "ground-cost credit withdrawn")

    paid_note = " (fronted ground cost)" if paid_flag else ""
    upi_note = f" · `{upi}`" if upi else ""
    db.log_admin_action(chat_id, admin_uid, admin_name, "set_collector", target_name=name)

    return {
        "collector_uid": uid,
        "collector_name": name,
        "collector_paid_ground": paid_flag,
        "collector_upi": upi,
        "source": source,
        "announcement": f"📦 Collector: {_esc_md(name_of(chat_id, member))}{paid_note}{upi_note}{credit_note}",
    }


def set_collector_rotation(chat_id: int, enabled: bool) -> dict:
    """Toggle round-robin collector auto-assignment at /settle_dues."""
    db.update_chat_settings(chat_id, collector_rotation=1 if enabled else 0)
    if enabled:
        announcement = (
            "🔄 Collector rotation ON — each /settle_dues without a staged "
            "collector auto-assigns the next IN member in turn."
        )
    else:
        announcement = "🔄 Collector rotation OFF."
    return {"enabled": enabled, "announcement": announcement}


@db.atomic
def mark_paid(
    chat_id: int,
    token: str,
    actor_uid: int,
    actor_name: str,
    amount: int | None = None,
    is_admin: bool = False,
    known_identity: int | str | None = None,
    receiver: int | str | None = None,
    allow_extra: bool = False,
    game: int | None = None,
    past: bool = False,
    shown: int | None = None,
) -> dict:
    """Record a payment from a member.

    More than they owe is refused (duesTooMuch) unless allow_extra: nearly
    always it is the same payment entered twice — two admins, a retried page,
    a stale list — and it left people who had paid with a credit nobody could
    explain. Money really given in advance is recorded with allow_extra.

    receiver — who got the money (see _allocate): None = whoever they owe,
    "fund", or a collector's user id.

    Permitted when actor_uid is an admin (is_admin=True) or when they have
    ever been the collector on any past game closure for this chat — not
    just the most recent one. No time/count limit: once trusted to collect,
    that trust doesn't silently expire the next time someone else closes a
    game.

    amount=None defaults to the member's full outstanding balance, or with
    game to what they owe for that game (past: for everything before it).

    shown — what the page said they owe for `game`. If that isn't so any more,
    or amount is above it, nothing is recorded (staleAmount): the rest would
    land on another game.

    known_identity — bypasses name resolution when the caller already knows
    the concrete identity (int user_id or str proxy_name), e.g. the payment
    panel picks a row straight from its own balances snapshot. Without this,
    re-resolving by name can raise on an ambiguous shared first name, or
    (before the ledger-history lookup in _resolve_member) fail entirely for
    a real user no longer in the active-members table.
    """
    if known_identity is not None:
        if isinstance(known_identity, int):
            member = _canonicalize_member(chat_id, known_identity, token)
        else:
            member = _canonicalize_member(chat_id, None, known_identity)
    else:
        all_names = _known_proxy_names(chat_id)
        member = _resolve_member(chat_id, token, dues_names=all_names)

    # Permission check: admin OR anyone who has ever collected for this chat
    if not is_admin:
        if not db.has_ever_been_collector(chat_id, actor_uid):
            raise insufficientPermissions(
                "Only admins or a past collector can record payments."
            )

    # Default amount = full outstanding balance
    owed = _owed(chat_id, member)
    if amount is None:
        amount = owed if game is None else sum(p["amount"] for p in payees_for(
            chat_id, member["user_id"], member["member_name"] if member["user_id"] is None else None, game, past))
        if amount <= 0:
            raise incorrectParameter(
                f"{name_of(chat_id, member)} has no outstanding balance to mark as paid."
            )

    if amount <= 0:
        raise incorrectParameter("Payment amount must be positive.")
    if shown is not None and game is not None:
        due = sum(p["amount"] for p in payees_for(
            chat_id, member["user_id"], member["member_name"] if member["user_id"] is None else None, game, past))
        if due != shown or amount > due:
            raise staleAmount(f"Not recorded: {name_of(chat_id, member)} owes {_money.fmt(chat_id, due)} for this game now."
                              if due else f"Not recorded: {name_of(chat_id, member)} doesn't owe anything for this game now.")
    if not allow_extra:
        _refuse_too_much(chat_id, member, owed, amount)
    extra = amount - max(0, owed)

    rows, went = _allocate(chat_id, member["user_id"], member["member_name"], amount, receiver, game, past)
    _write_payment(chat_id, member["user_id"], member["member_name"], rows,
                   f"noted by {actor_name}", actor_uid, actor_name)
    db.log_admin_action(chat_id, actor_uid, actor_name, "mark_paid",
                        target_name=member["member_name"], details=f"{_money.fmt(chat_id, amount)}")

    went_to = _went(chat_id, went)
    return {
        "member_name": member["member_name"],
        "user_id": member["user_id"],
        "amount": amount,
        "went_to": went_to,
        "by": actor_name,
        "receipt": _receipt(chat_id, name_of(chat_id, member), went, f"noted by {actor_name}")
                   + (f", {_money.fmt(chat_id, extra)} kept for their next game" if extra > 0 else ""),
        "announcement": f"✅ Payment: {_esc_md(name_of(chat_id, member))} paid {_money.fmt(chat_id, amount)} "
                        f"({_esc_md(went_to)}, noted by {_esc_md(actor_name)})",
    }


def _owed(chat_id: int, member: dict) -> int:
    return (db.get_dues_balance(chat_id, user_id=member["user_id"]) if member["user_id"] is not None
            else db.get_dues_balance(chat_id, member_name=member["member_name"]))


def _refuse_too_much(chat_id: int, member: dict, owed: int, amount: int) -> None:
    name = name_of(chat_id, member)
    if amount <= max(0, owed):
        return
    raise duesTooMuch(
        f"{name} owes {_money.fmt(chat_id, owed)}, so {_money.fmt(chat_id, amount)} is "
        f"{_money.fmt(chat_id, amount - owed)} too much. Nothing was recorded." if owed > 0 else
        f"{name} doesn't owe anything now, so nothing was recorded. It may already be marked paid.",
        name=name, owed=max(0, owed), amount=amount)


def credits(chat_id: int, balances: list | None = None) -> list[dict]:
    """Who the group owes, each with `why` — the balances shown as "in credit"."""
    rows = balances if balances is not None else all_dues(chat_id)["balances"]
    return [{**b, "why": credit_reason(chat_id, b["user_id"], b["member_name"])}
            for b in rows if b["balance"] < 0]


def credit_reason(chat_id: int, user_id: int | None, member_name: str | None = None) -> str:
    """Why someone is in credit, in a few words: the ledger entry that took
    them past zero. "" when they aren't."""
    entries = db.get_dues_entries(chat_id, user_id=user_id,
                                  member_name=member_name if user_id is None else None, limit=1_000_000)[::-1]
    # One payment can be several rows (a row per game): read it as one.
    steps: list[dict] = []
    for e in entries:
        same = steps and steps[-1]["entry_type"] == e["entry_type"] == "payment" \
            and steps[-1].get("created_at") == e.get("created_at")
        if same:
            steps[-1]["amount"] += e["amount"]
        else:
            steps.append(dict(e))
    total, cross = 0, None
    for e in steps:
        before, total = total, total + e["amount"]
        if total >= 0:
            cross = None
        elif before >= 0:
            cross = (e, before)
    if cross is None:
        return ""
    e, before = cross
    kind, memo = e["entry_type"], _memo(e)[1][:80]
    amount = _money.fmt(chat_id, abs(e["amount"]))
    if kind == "payment":
        why = f"paid {amount} when {_money.fmt(chat_id, before) if before else 'nothing'} was owed"
    elif kind == "penalty":
        why = f"the {memo} penalty ({amount}) came off after they paid"
    elif kind == "cancel_credit":
        why = f"{memo.removeprefix('cancelled: ') or 'a game'} was reversed after they paid"
    elif kind == "waiver":
        why = f"{amount} was waived when {_money.fmt(chat_id, before) if before else 'nothing'} was owed"
    elif kind == "reimbursement" and e.get("rollcall_id") is not None:
        why = f"paid the ground ({amount})"
    else:
        why = f"{ENTRY_LABELS.get(kind, kind).lower()} of {amount}" + (f": {memo}" if memo else "")
    try:
        from datetime import datetime
        return f"{why}, {datetime.fromisoformat(str(e['created_at'])[:10]).strftime('%d %b').lstrip('0')}"
    except (ValueError, KeyError):
        return why


@db.atomic
def pay_back(chat_id: int, token: str, actor_uid: int, actor_name: str,
             known_identity: int | str | None = None, amount: int | None = None) -> dict:
    """The group gave someone in credit their money back (admins). At most the
    credit. What a game's collector had been handed too much is taken off what
    they collected, so their own balance stays right; the rest is a plain
    adjustment. The fund is not touched: payments never went through it."""
    member = _member_for(chat_id, token, known_identity)
    credit = -_owed(chat_id, member)
    name = member["member_name"]
    if credit <= 0:
        raise incorrectParameter(f"{name} isn't in credit, so there's nothing to pay back.")
    amount = credit if amount is None else amount
    if not 0 < amount <= credit:
        raise incorrectParameter(f"{name} is {_money.fmt(chat_id, credit)} in credit — enter up to that.")
    note, rest, games = f"paid back, noted by {actor_name}", amount, {}
    for e in db.get_dues_entries(chat_id, user_id=member["user_id"],
                                 member_name=name if member["user_id"] is None else None, limit=1_000_000):
        rc = e.get("rollcall_id")
        if e["entry_type"] == "payment" and (e.get("memo") or "").startswith(_FINE):
            continue        # never went through a collector
        if rc is not None and e["entry_type"] in (*_GAME_CHARGE_TYPES, "payment"):
            g = games.setdefault(rc, {"net": 0, "got": {}})
            g["net"] += e["amount"]
            memo = e.get("memo") or ""
            if e["entry_type"] == "payment" and memo.startswith(_COLLECTED):
                who = memo[len(_COLLECTED):].split(", ", 1)[0]
                g["got"][who] = g["got"].get(who, 0) - e["amount"]
    for rc, g in sorted(games.items(), reverse=True):
        if ("u", member["user_id"]) in _game_nets(rc, ("received",)):
            continue        # they collect this game now: taking it off their takings would undo it
        over = -g["net"]
        for who, got in g["got"].items():
            take = min(rest, over, got)
            if take <= 0:
                continue
            db.add_dues_entry(chat_id, rc, member["user_id"], name, "payment", take,
                              f"{_COLLECTED}{who}, {note}", actor_uid, actor_name)
            c = db.get_game_closure(rc) or {}
            _write_entries(_received_deltas(chat_id, rc, c.get("collector_uid"), c.get("collector_name"),
                                            bool(c.get("collector_paid_ground")), actor_uid, actor_name))
            rest, over = rest - take, over - take
    if rest:
        db.add_dues_entry(chat_id, None, member["user_id"], name, "adjustment", rest, note, actor_uid, actor_name)
    db.log_admin_action(chat_id, actor_uid, actor_name, "pay_back", target_name=name,
                        details=_money.fmt(chat_id, amount))
    text = f"💸 {_esc_md(name_of(chat_id, member))} was paid back {_money.fmt(chat_id, amount)} (noted by {_esc_md(actor_name)})"
    return {"member_name": name, "user_id": member["user_id"], "amount": -amount, "by": actor_name,
            "receipt": text, "announcement": text}


@db.atomic
def self_paid(
    chat_id: int,
    user_id: int,
    member_name: str,
    amount: int | None = None,
    source: str = "web",
    game: int | None = None,
) -> dict:
    """Member self-reports a payment. No admin/collector check; capped at
    outstanding. game: it is for that game first."""
    outstanding = db.get_dues_balance(chat_id, user_id=user_id)
    if outstanding <= 0:
        raise incorrectParameter("You have no outstanding dues.")

    if amount is None:
        amount = outstanding
    if amount > outstanding:
        amount = outstanding  # cap — no credit via self-report

    if amount <= 0:
        raise incorrectParameter("Payment amount must be positive.")

    rows, went = _allocate(chat_id, user_id, member_name, amount, None, game)
    note = f"self-reported ({source})"
    _write_payment(chat_id, user_id, member_name, rows, note, user_id, member_name)
    went_to = _went(chat_id, went)
    return {
        "member_name": member_name,
        "user_id": user_id,
        "amount": amount,
        "went_to": went_to,
        "receipt": _receipt(chat_id, member_name, went, "self-reported"),
        "announcement": f"✅ {_esc_md(member_name)} marked {_money.fmt(chat_id, amount)} as paid "
                        f"({_esc_md(went_to)}, self-reported)",
    }


# ── Who a member pays, and who got the money ──────────────────────────────────
# A collector who paid the ground holds a credit for it. The money players
# hand them pays that credit back, so each payment they receive is also a
# "received" row (+) on the collector: without it they kept the cash AND the
# credit. Every payment for a game carries that game's rollcall_id; the memo
# prefix below says the collector (not the fund) got it.
_COLLECTED = "collected by "
# Stored in the ledger, whose rows never change; people read FUND instead.
_TO_FUND = "to the fund"
_FINE = "to the fund for a fine"      # a payment of that game's fine, not of its share
FUND = "Treasury Fund Balance"        # the owner's name for it, 2026-12-31
# An old balance someone is to be paid ("/import_dues Sanat sanat@upi"): it has
# no game to say so, so its rows, and what is paid off it, start with
# "payto:<user id, or empty>:<UPI>:<name>:". A machine key like "owner:", never
# shown (_memo takes it off, entry_text says it in words).
_PAY_TO = "payto:"


def _pay_key(to: dict) -> str:
    from urllib.parse import quote
    uid = to["user_id"] if to["user_id"] is not None else ""
    return f"{_PAY_TO}{uid}:{quote(to['upi'] or '', safe='')}:{quote(to['name'], safe='')}:"


def _memo(e: dict) -> tuple[dict | None, str]:
    """({user_id, upi, name, id} of who an old balance is to be paid to, the
    note as people may read it). id: their user id; for someone who isn't in
    the group, "x" + a hash of the name, the same in every list."""
    memo = (e.get("memo") or "").strip()
    m = re.match(rf"{_PAY_TO}(\d*):([^:]*):([^:]*):", memo)
    if not m:
        return None, memo
    import hashlib
    from urllib.parse import unquote
    uid, upi, name = int(m[1]) if m[1] else None, unquote(m[2]) or None, unquote(m[3])
    who = uid if uid is not None else "x" + hashlib.sha256(name.lower().encode()).hexdigest()[:10]
    return {"user_id": uid, "upi": upi, "name": name, "id": who}, memo[m.end():]
_SEASON_RESET = "Season reset — balance cleared"


def payees(chat_id: int, user_id: int | None, member_name: str | None = None) -> list[dict]:
    """What a member owes, split by who should get it. The amounts add up to
    their balance; [] when they owe nothing.

    [{amount, upi, receiver_uid, receiver_name, parts: [{rollcall_id, label,
    amount}]}] — a game's cost goes to its collector (their address, else the
    group's), penalties and anything else to the fund's (/set_treasury_upi,
    else the group's). One address is one payee.

    Money not tied to a game (a waiver, a credit, an old payment) clears what
    was owed when it was recorded, and only what is left of it a later charge:
    a fine charged after a waived game is still all a fine.

    The "Penalties" part carries `fines`: [{rollcall_id, amount}], the games
    they are for (by_game)."""
    games: dict = {}
    fines: dict = {}        # game (None: no game) → its penalties
    took: dict = {}         # game → what they hold of its players' money
    old: dict = {}          # id of who is to be paid an old balance → how much
    whom: dict = {}         # the same id → them, with the UPI last given
    other = credit = total = 0

    def left(owed: int) -> int:
        nonlocal credit
        used = min(credit, max(0, owed))
        credit -= used
        return owed - used

    def order(rc):
        return (rc is not None, rc or 0)

    def net_fines():
        """A fine taken off after it was paid pays for the others first."""
        over = sum(-v for v in fines.values() if v < 0)
        for rc in sorted(fines, key=order):
            if fines[rc] < 0:
                fines[rc] = 0
            use = min(over, fines[rc])
            fines[rc] -= use
            over -= use
        return over
    for e in reversed(db.get_dues_entries(chat_id, user_id=user_id, member_name=member_name, limit=1_000_000)):
        kind, amount, rc = e["entry_type"], e["amount"], e.get("rollcall_id")
        to = _memo(e)[0] if rc is None else None
        if to is not None:
            old[to["id"]] = old.get(to["id"], 0) + amount
            whom[to["id"]] = {**to, "upi": to["upi"] or whom.get(to["id"], {}).get("upi")}
        elif kind == "penalty" or kind == "payment" and (e.get("memo") or "").startswith(_FINE):
            fines[rc] = fines.get(rc, 0) + amount
        elif rc is not None and kind in (*_GAME_CHARGE_TYPES, "payment", _GAME_REIMBURSEMENT_TYPE, "received"):
            games[rc] = games.get(rc, 0) + amount       # a collector's ground credit and takings are their game's
            took[rc] = took.get(rc, 0) + (amount if kind == "received" else 0)
        elif amount > 0:
            other += amount
        else:
            credit -= amount
        total += amount
        if total == 0 and kind == "adjustment" and e.get("memo") == _SEASON_RESET:
            games, fines, old, other, credit = {}, {}, {}, 0, 0       # a clean start
        elif credit:        # old balances first, then penalties, then the oldest games
            other, spare = left(other), net_fines()
            old = {uid: left(n) for uid, n in old.items()}
            fines = {rc: left(fines[rc]) for rc in sorted(fines, key=order)}
            if spare:
                fines[None] = fines.get(None, 0) - spare
            games = {rc: left(games[rc]) for rc in sorted(games)}
    # A game reversed after it was paid (or a fine taken off) is only known to
    # be over at the end: settling the game again uses its own payment first.
    # More than a game's share, handed to its collector: that game's own fine.
    for rc in [rc for rc, n in games.items() if n < 0 and fines.get(rc, 0) > 0]:
        use = min(-games[rc], fines[rc])
        games[rc] += use
        fines[rc] -= use
    credit += sum(-v for v in (*games.values(), *old.values()) if v < 0) + net_fines()
    other = left(other)
    old = {uid: n for uid, n in ((uid, left(n)) for uid, n in old.items()) if n > 0}
    fines = {rc: n for rc, n in ((rc, left(fines[rc])) for rc in sorted(fines, key=order)) if n > 0}
    penalties = sum(fines.values())
    games = {rc: n for rc, n in ((rc, left(games[rc])) for rc in sorted(games)) if n > 0}

    settings = get_dues_settings(chat_id)
    group_upi = settings.get("upi_vpa")
    fund_upi = pay_addresses(chat_id)["fund"]
    out: list[dict] = []

    mine: list = []     # payees holding what is left of a game they collected themselves

    def add(amount, upi, uid, name, rc, label, own=False):
        # That is the fund's: never another collector's, even at one address.
        same = next((p for p in out if (p["upi"] == upi or upi is None)
                     and (uid is None or p["receiver_uid"] is None or p["receiver_uid"] == uid)
                     and not (own and p["receiver_uid"] is not None)
                     and not (uid is not None and any(p is x for x in mine))), None)
        if same is None:
            same = {"amount": 0, "upi": upi, "receiver_uid": uid, "receiver_name": name, "parts": []}
            out.append(same)
        elif uid is not None:
            same.update(receiver_uid=uid, receiver_name=name)
        same["amount"] += amount
        same["parts"].append({"rollcall_id": rc, "label": label, "amount": amount})
        if own:
            mine.append(same)
    for rc, amount in games.items():
        c = db.get_game_closure(rc) or {}
        title = game_name(chat_id, c.get("title"), rc)
        uid = c.get("collector_uid")
        if took.get(rc) or uid is not None and uid == user_id:
            # They collected this one: what they still owe is the group's.
            add(amount, fund_upi, None, None, rc, f"{title} (you collected)", own=True)
        else:
            add(amount, c.get("collector_upi") or c.get("group_upi") or group_upi, uid, collector_label(chat_id, c) if uid else None, rc, title)
    if penalties:
        add(penalties, fund_upi, None, None, None, "Penalties")
        out_part = next(x for p in out for x in p["parts"] if x["label"] == "Penalties")
        out_part["fines"] = [{"rollcall_id": rc, "amount": n} for rc, n in fines.items()]
    if other:
        add(other, group_upi or fund_upi, None, None, None, "Other balance")
    for who, amount in old.items():
        # To their own address, never the group's: without one, people are told
        # to ask. One payee with what they collect at that same address.
        to = whom[who]
        upi = _receiver_upi(chat_id, to)
        same = next((p for p in out if p["receiver_uid"] == who and (p["upi"] == upi or upi is None)), None)
        if same is None:
            same = {"amount": 0, "upi": upi, "receiver_uid": who, "receiver_name": _receiver_label(chat_id, to), "parts": []}
            out.append(same)
        same["amount"] += amount
        same["parts"].append({"rollcall_id": None, "label": "Old balance", "amount": amount, "old": _pay_key(to)})
    for p in out:
        p["to"] = payee_name(chat_id, p["upi"], p["receiver_name"], [x["label"] for x in p["parts"]])
    return out


def by_game(chat_id: int, user_id: int | None, member_name: str | None = None) -> list[dict]:
    """What a member owes game by game, newest first: [{rollcall_id, label,
    on (the label with its day), share, fines, amount, to: [{amount,
    receiver_uid, receiver_name}]}]. The amounts add up to their balance, each
    game's `to` (who gets it) to its amount. rollcall_id None: owed for no game
    in particular."""
    out: dict = {}

    def slot(rc):
        return out.setdefault(rc, {"rollcall_id": rc, "share": 0, "fines": 0, "amount": 0, "to": []})
    for p, x in ((p, x) for p in receivers(payees(chat_id, user_id, member_name)) for x in p["parts"]):
        for rc, kind, n in ([(f["rollcall_id"], "fines", f["amount"]) for f in x["fines"]] if "fines" in x
                            else [(x["rollcall_id"], "share", x["amount"])]):
            s = slot(rc)
            s[kind] += n
            s["amount"] += n
            who = next((t for t in s["to"] if t["receiver_uid"] == p["receiver_uid"]), None)
            if who is None:
                who = {"amount": 0, "receiver_uid": p["receiver_uid"], "receiver_name": p["receiver_name"]}
                s["to"].append(who)
            who["amount"] += n
    for rc, s in out.items():
        row = (db.get_game_closure(rc) or db.get_rollcall(rc) or {}) if rc is not None else {}
        s["label"] = game_name(chat_id, row.get("title"), rc) if rc is not None else "Other"
        s["on"] = game_on(chat_id, row.get("title"), rc) if rc is not None else "Other dues"
    return sorted(out.values(), key=lambda s: -(s["rollcall_id"] or 0))


def _receiver_label(chat_id: int, to: dict) -> str:
    """Who an old balance is paid to, by the name they have now."""
    if to["user_id"] is None:
        return to["name"]
    info = db.get_member_display_info(chat_id, to["user_id"]) or {}
    return name_of(chat_id, {"user_id": to["user_id"], "member_name": info.get("first_name") or to["name"]})


def _receiver_upi(chat_id: int, to: dict) -> str | None:
    """The UPI given with the list, else the one they last collected with."""
    return to["upi"] or (db.get_last_collector_upi(chat_id, to["user_id"]) if to["user_id"] is not None else None)


def by_receiver(owed: list[dict]) -> list[dict]:
    """receivers(), one entry a person: someone who collected two games at two
    addresses is one answer to "Who received it?"."""
    out: dict = {}
    for p in receivers(owed):
        k = p["receiver_uid"]
        out[k] = p if k not in out else {**out[k], "amount": out[k]["amount"] + p["amount"],
                                         "parts": out[k]["parts"] + p["parts"]}
    return list(out.values())


def receivers(owed: list[dict]) -> list[dict]:
    """payees(), split by who the money is for, not by address: a collector
    whose UPI is also the fund's gets the ground share, the fund the fines.
    One transfer may pay both; what is recorded says how much each got."""
    out: list = []

    def fund_part(p, parts):
        same = next((x for x in out if x["receiver_uid"] is None and x["upi"] == p["upi"]), None)
        n = sum(x["amount"] for x in parts)
        if same is None:
            out.append({**p, "receiver_uid": None, "receiver_name": None, "to": FUND, "parts": parts, "amount": n})
        else:
            same.update(parts=same["parts"] + parts, amount=same["amount"] + n)
    for p in owed:
        fund = [x for x in p["parts"] if "fines" in x or x["rollcall_id"] is None and "old" not in x]
        games = [x for x in p["parts"] if x not in fund]
        if p["receiver_uid"] is None or not fund or not games:
            if p["receiver_uid"] is not None and not games:
                fund_part(p, fund)
            else:
                out.append(p)
            continue
        out.append({**p, "to": p["receiver_name"], "parts": games, "amount": sum(x["amount"] for x in games)})
        fund_part(p, fund)
    return out


def payees_for(chat_id: int, user_id: int | None, member_name: str | None, game: int, past: bool = False) -> list[dict]:
    """payees() for one game only, or (past) for everything but that game.
    game 0: what is owed for no game in particular."""
    def keep(rc):
        return ((rc or 0) == (game or 0)) != past
    out = []
    for p in payees(chat_id, user_id, member_name):
        parts = []
        for x in p["parts"]:
            if "fines" in x:
                some = [f for f in x["fines"] if keep(f["rollcall_id"])]
                if some:
                    parts.append({**x, "fines": some, "amount": sum(f["amount"] for f in some), "split": True})
            elif keep(x["rollcall_id"]):
                parts.append(x)
        if parts:
            out.append({**p, "parts": parts, "amount": sum(x["amount"] for x in parts)})
    return out


def payee_name(chat_id: int, upi: str | None, receiver_name: str | None, labels: list) -> str:
    """Who to pay, in words: the collector; "Treasury Fund Balance (fines)" when it
    is only penalties; else the fund or the group, whose address it is."""
    if receiver_name:
        return receiver_name
    if labels and all(x == "Penalties" for x in labels):
        return f"{FUND} (fines)"
    treasury = get_dues_settings(chat_id).get("treasury_upi")
    return FUND if treasury and upi == treasury else "the group"


def pay_addresses(chat_id: int, collector_upi: str | None = None) -> dict:
    """The addresses `payees` uses: a game's share goes to its collector's,
    else the group's; fines to the treasury's, else the group's."""
    s = get_dues_settings(chat_id)
    return {"game": collector_upi or s.get("upi_vpa"), "fund": s.get("treasury_upi") or s.get("upi_vpa"),
            "own": bool(collector_upi)}


def game_addresses(chat_id: int, c: dict) -> dict:
    """pay_addresses for one settled game, from its closure: its collector's
    address, else the group's as it was when the game was settled."""
    to = pay_addresses(chat_id, c.get("collector_upi") or None)
    return to if to["own"] else {**to, "game": c.get("group_upi") or to["game"]}


def _allocate(chat_id: int, user_id, member_name: str, amount: int, receiver,
              game: int | None = None, past: bool = False) -> tuple[list[dict], str | None]:
    """Which game each part of a payment is for and who got it.

    receiver: None — whoever they owe (each their part; an amount equal to one
    part is that part), "fund", or a collector's user id.
    game — it is for that game first (past: for the ones before it first);
    only what is left over goes to the rest.
    Returns ([{rollcall_id, amount, collector}], [(amount, "Ravi" or FUND)]):
    always said, also when there was only one place it could go."""
    name_ = member_name if user_id is None else None
    owed = payees(chat_id, user_id, name_)
    if game is not None:
        owed = payees_for(chat_id, user_id, name_, game, past)
        if amount > sum(p["amount"] for p in owed):
            owed = receivers(owed) + payees_for(chat_id, user_id, name_, game, not past)
    owed = receivers(owed)

    def pieces(p, collected):
        name = p["receiver_name"] if collected else None
        last = next((x["rollcall_id"] for x in reversed(p["parts"]) if x["rollcall_id"] is not None), None)
        out = []
        for x in p["parts"]:
            if x.get("split") and not name:      # these games' fines, not simply the oldest
                out += [{"rollcall_id": f["rollcall_id"], "amount": f["amount"], "collector": None, "fine": True}
                        for f in x["fines"]]
            else:
                out.append({"rollcall_id": x["rollcall_id"] if x["rollcall_id"] is not None or not name or "old" in x
                            else last, "amount": x["amount"], "collector": name, "old": x.get("old")})
        return out
    if receiver == "fund":
        order = [x for p in sorted(owed, key=lambda p: p["receiver_uid"] is not None) for x in pieces(p, False)]
    elif receiver is not None:
        mine = [p for p in owed if p["receiver_uid"] == receiver]
        if not mine:
            raise incorrectParameter(f"They don't owe that collector anything — pick someone else, or {FUND}.")
        order = [x for p in mine for x in pieces(p, True)]
    else:
        exact = [p for p in owed if p["amount"] == amount]
        order = [x for p in (exact[:1] or owed) for x in pieces(p, p["receiver_uid"] is not None)]
    rows: list[dict] = []
    rest = amount
    for x in order:
        take = min(rest, x["amount"])
        if take:
            rows.append({**x, "amount": take})
            rest -= take
    if rest:                                   # more than they owe that one
        if rows:
            rows[-1]["amount"] += rest
        else:
            rows.append({"rollcall_id": None, "amount": rest, "collector": None})
    merged: dict = {}
    for r in rows:
        k = (r["rollcall_id"], r["collector"], r.get("fine"), r.get("old"))
        merged.setdefault(k, {**r, "amount": 0})["amount"] += r["amount"]
    rows = list(merged.values())
    sums: dict = {}
    for r in rows:
        who = r["collector"] or FUND
        sums[who] = sums.get(who, 0) + r["amount"]
    return rows, [(n, who) for who, n in sums.items()]


def _went(chat_id: int, went: list) -> str:
    """"to Ravi", or "₹40 to Ravi + ₹50 to Treasury Fund Balance"."""
    if len(went) == 1:
        return f"to {went[0][1]}"
    return " + ".join(f"{_money.fmt(chat_id, n)} to {who}" for n, who in went)


def _receipt(chat_id: int, name: str, went: list, by: str) -> str:
    """A line for each place the money went (owner, 2026-12-31)."""
    return "\n".join(f"✅ {_esc_md(name)} — {_money.fmt(chat_id, n)} to {_esc_md(who)}, {_esc_md(by)}" for n, who in went)


def _write_payment(chat_id: int, user_id, member_name: str, rows: list[dict], note: str,
                   actor_uid: int, actor_name: str) -> None:
    for r in rows:
        memo = (f"{_COLLECTED}{r['collector']}, {note}" if r["collector"]
                else f"{_FINE}, {note}" if r.get("fine")
                else f"{_TO_FUND}, {note}")
        if r.get("old"):
            memo = r["old"] + memo
        db.add_dues_entry(chat_id, r["rollcall_id"], user_id, member_name, "payment",
                          -r["amount"], memo, actor_uid, actor_name)
    for rc in {r["rollcall_id"] for r in rows if r["collector"] and r["rollcall_id"] is not None}:
        c = db.get_game_closure(rc) or {}
        _write_entries(_received_deltas(chat_id, rc, c.get("collector_uid"), c.get("collector_name"),
                                        bool(c.get("collector_paid_ground")), actor_uid, actor_name))


def _collected(rollcall_id: int) -> int:
    """What a game's collector has been handed by players."""
    return -sum(e["amount"] for e in db.get_dues_entries_for_rollcall(rollcall_id)
                if e["entry_type"] == "payment" and (e.get("memo") or "").startswith(_COLLECTED))


def _received_deltas(chat_id: int, rollcall_id: int, uid, name, paid_ground: bool,
                     admin_uid: int, admin_name: str) -> list[dict]:
    """Rows that bring the "received" side of a game to what players handed
    its collector — nothing for one who didn't pay the ground (they hold no
    credit, and pass the money on to the ground). Moves with the collector,
    like the ground credit; idempotent."""
    want = {("u", uid): _collected(rollcall_id)} if uid is not None and paid_ground else {}
    have = _game_nets(rollcall_id, ("received",))
    out = []
    for key in [*have, *(k for k in want if k not in have)]:
        delta = want.get(key, 0) - have.get(key, {}).get("net", 0)
        if delta:
            who = have.get(key) or {"user_id": uid, "member_name": name or "Collector"}
            out.append(dict(chat_id=chat_id, rollcall_id=rollcall_id, user_id=who["user_id"],
                            member_name=who["member_name"], entry_type="received", amount=delta,
                            memo="from players", created_by_uid=admin_uid, created_by_name=admin_name))
    return out


def uncounted_collections(chat_id: int) -> list[dict]:
    """Payments recorded before "received" rows existed, by game whose
    collector paid the ground: what that collector was probably handed but
    still holds credit for. Read only — an admin decides (scripts/
    data_audit.py --collector-credits). A payment is taken for the latest game settled
    before it that the payer had a share in, as /my_dues told them."""
    paid = {c["rollcall_id"]: c for c in db.get_game_closures(chat_id)
            if c.get("collector_uid") and c.get("collector_paid_ground")}
    latest: dict = {}
    sums: dict = {}
    for e in reversed(db.get_dues_entries(chat_id, limit=1_000_000)):
        key = ledger_key(chat_id, e.get("user_id"), e["member_name"])
        if e["entry_type"] == "share":
            latest[key] = e["rollcall_id"]
        elif (e["entry_type"] == "payment" and e.get("rollcall_id") is None
              and not (e.get("memo") or "").startswith((_TO_FUND, _PAY_TO))):
            c = paid.get(latest.get(key))
            if c and key != ("u", c["collector_uid"]):
                sums[c["rollcall_id"]] = sums.get(c["rollcall_id"], 0) - e["amount"]
    return [{"rollcall_id": rc, "title": paid[rc]["title"], "collector_uid": paid[rc]["collector_uid"],
             "collector_name": paid[rc]["collector_name"], "amount": n,
             "balance": db.get_dues_balance(chat_id, user_id=paid[rc]["collector_uid"])}
            for rc, n in sorted(sums.items())]


def expected_share(chat_id, fee_text, in_count: int) -> int | None:
    """What each player will be charged if the game settles as it stands, in
    stored units — rounded up exactly as close_game rounds. None when the
    fee can't be read, nobody is IN, or the group doesn't use dues (then the
    plain split is shown)."""
    if chat_id is None or not in_count:
        return None
    chat = db.get_or_create_chat(chat_id) or {}
    if not chat.get("dues_enabled"):
        return None
    cost = _parse_ground_cost(fee_text, chat_id)
    if cost <= 0:
        return None
    return compute_shares(cost, 0, in_count, chat.get("dues_round_step") or 10)[0]


def reimburse(
    chat_id: int,
    token: str,
    amount: int,
    reason: str,
    admin_uid: int,
    admin_name: str,
    rollcall_id: int | None = None,
    known_identity: int | str | None = None,
) -> dict:
    """Issue a reimbursement credit to a member (admin only)."""
    if amount <= 0:
        raise incorrectParameter("Reimbursement amount must be positive.")
    member = _member_for(chat_id, token, known_identity)

    db.add_dues_entry(
        chat_id, rollcall_id, member["user_id"], member["member_name"],
        "reimbursement", -amount,
        reason or "admin reimbursement", admin_uid, admin_name,
    )
    db.log_admin_action(chat_id, admin_uid, admin_name, "reimburse",
                        target_name=member["member_name"], details=f"{_money.fmt(chat_id, amount)}")

    return {
        "member_name": member["member_name"],
        "amount": amount,
        "announcement": f"💸 Reimbursed {_money.fmt(chat_id, amount)} to {_esc_md(name_of(chat_id, member))}: {_esc_md(reason or '')}".strip(),
    }


# ── Ad-hoc joiner ─────────────────────────────────────────────────────────────

@db.atomic
def add_adhoc(
    chat_id: int,
    token: str,
    admin_uid: int,
    admin_name: str,
    rollcall_id: int | None = None,
    known_identity: int | str | None = None,
    new_name: str | None = None,
) -> dict:
    """Charge a late-joining player a settled game's per-head fee: the most
    recent one, or exactly rollcall_id (the web picks both by id).

    Also adds a fund 'adjustment' matching per_head so the fund accounts for
    the extra income.
    """
    closure = db.get_game_closure(rollcall_id) if rollcall_id else db.get_latest_game_closure(chat_id)
    if closure is None or closure["chat_id"] != chat_id:
        raise duesNothingToClose("No closed game found. Close a game first with /settle_dues.")
    _refuse_past_season(chat_id, closure)

    if new_name is not None:            # nobody the group knows yet
        from services import players
        who = players._new_person(chat_id, new_name)
        players.require_free_name(closure["rollcall_id"], who)
        known_identity, token = who["user_id"] if who["user_id"] is not None else who["member_name"], who["member_name"]
    if known_identity is not None:
        member = _canonicalize_member(chat_id, known_identity if isinstance(known_identity, int) else None,
                                      token if isinstance(known_identity, int) else known_identity)
        if _charged_for(chat_id, closure["rollcall_id"], member["user_id"], member["member_name"]):
            raise incorrectParameter(f"{name_of(chat_id, member)} is already charged for this game.")
    else:
        member = _resolve_member(chat_id, token, dues_names=_known_proxy_names(chat_id))
    per_head = closure["per_head"]
    rc_id = closure["rollcall_id"]

    db.add_dues_entry(
        chat_id, rc_id, member["user_id"], member["member_name"],
        "adhoc", per_head,
        f"ad-hoc joiner — {closure['title']}", admin_uid, admin_name,
    )
    db.add_fund_transaction(
        chat_id, rc_id, "adjustment", per_head,
        f"ad-hoc: {member['member_name']} — {closure['title']}", admin_uid, admin_name,
    )
    db.log_admin_action(chat_id, admin_uid, admin_name, "add_adhoc",
                        target_name=member["member_name"])
    from services import players        # they played: in their stats, and in the split if it is redone
    players.also_played(chat_id, rc_id, member["user_id"], member["member_name"])

    return {
        "member_name": member["member_name"],
        "label": name_of(chat_id, member),
        "per_head": per_head,
        "announcement": f"➕ Ad-hoc: {_esc_md(name_of(chat_id, member))} joined '{_esc_md(closure['title'])}' → {_money.fmt(chat_id, per_head)}",
    }


def _charged_for(chat_id: int, rollcall_id: int, user_id, member_name: str) -> bool:
    want = ledger_key(chat_id, user_id, member_name)
    return any(n["net"] > 0 and ledger_key(chat_id, n["user_id"], n["member_name"]) == want
               for n in _game_nets(rollcall_id, _GAME_CHARGE_TYPES).values())


def adhoc_addable(chat_id: int, rollcall_id: int) -> list[dict]:
    """Who can still be added to a settled game: not IN, not charged for it."""
    charged = {ledger_key(chat_id, n["user_id"], n["member_name"])
               for n in _game_nets(rollcall_id, _GAME_CHARGE_TYPES).values() if n["net"] > 0}
    return [o for o in penalty_addable(chat_id, rollcall_id) if o["_key"] not in charged]


# ── Per-game ledger nets ──────────────────────────────────────────────────────
# A game's ledger lines are never edited, so "what does this game still charge
# or credit" is always a SUM over its rows. Every reversal below writes the
# difference between that sum and the target — never a replay of individual
# rows. Replaying is what let a second /cancel_game_dues reverse the first
# close's shares a second time (phantom credits).

# Charges a cancel reverses. cancel_credit is included so earlier reversals
# net out of the next one.
_GAME_CHARGE_TYPES = ("share", "adhoc", "cancel_credit")
# Collector ground-cost credits are their own bucket: entry_type
# "reimbursement" carrying the game's rollcall_id (/reimburse never attaches
# one), withdrawn by "reimbursement" rows of the opposite sign. The bucket's
# sum is therefore always the credit currently standing for this game —
# including for rows written before this netting existed.
_GAME_REIMBURSEMENT_TYPE = "reimbursement"


def name_of(chat_id: int, who: dict) -> str:
    """What to call someone in anything people read (utils.names.person_label);
    `member_name` alone is for finding their entries."""
    from utils.names import person_label
    return person_label(chat_id, who.get("user_id"), who.get("member_name"))


def collector_label(chat_id: int, row: dict) -> str | None:
    """A game's collector (closure or rollcall row), as name_of()."""
    if not row.get("collector_name"):
        return row.get("collector_name")
    return name_of(chat_id, {"user_id": row.get("collector_uid"), "member_name": row["collector_name"]})


def _identity_key(user_id, member_name) -> tuple:
    if user_id is not None:
        return ("u", user_id)
    return ("n", (member_name or "").strip().lower())


def _game_nets(rollcall_id: int, entry_types) -> dict:
    """{identity: {"user_id", "member_name", "net"}} summed over this game's
    rows of the given types. member_name is the latest one written."""
    from services.account_merge import resolve_merged
    nets: dict = {}
    for e in db.get_dues_entries_for_rollcall(rollcall_id):
        if e["entry_type"] not in entry_types:
            continue
        if e.get("user_id") is not None:      # rows of a merged account are the person's
            e = {**e, "user_id": resolve_merged(e["user_id"])}
        key = _identity_key(e.get("user_id"), e.get("member_name"))
        slot = nets.setdefault(key, {"user_id": e.get("user_id"),
                                     "member_name": e.get("member_name"), "net": 0})
        slot["net"] += e["amount"]
        slot["member_name"] = e.get("member_name") or slot["member_name"]
    return nets


def _reimbursement_deltas(
    chat_id: int,
    rollcall_id: int | None,
    ground_cost: int,
    collector_uid: int | None,
    collector_name: str | None,
    paid_ground: bool,
    withdraw_memo: str,
    admin_uid: int,
    admin_name: str,
) -> list[dict]:
    """Entries that move this game's standing collector credit to its target:
    −ground_cost for the collector when they fronted it, 0 for everyone else.
    Idempotent — a second run with the same inputs returns []."""
    target: dict = {}
    if paid_ground and collector_uid and ground_cost > 0:
        target[("u", collector_uid)] = -ground_cost
    current = _game_nets(rollcall_id, (_GAME_REIMBURSEMENT_TYPE,)) if rollcall_id else {}
    out: list[dict] = []
    for key in list(current) + [k for k in target if k not in current]:
        delta = target.get(key, 0) - current.get(key, {}).get("net", 0)
        if delta == 0:
            continue
        if key in target:
            uid, name = collector_uid, collector_name or "Collector"
            memo = f"fronted ground cost {_money.fmt(chat_id, ground_cost)}"
        else:
            uid = current[key]["user_id"]
            name = current[key]["member_name"] or "Collector"
            memo = withdraw_memo
        out.append(dict(
            chat_id=chat_id, rollcall_id=rollcall_id, user_id=uid, member_name=name,
            entry_type=_GAME_REIMBURSEMENT_TYPE, amount=delta, memo=memo,
            created_by_uid=admin_uid, created_by_name=admin_name,
        ))
    return out


def _write_entries(entries: list[dict]) -> None:
    for e in entries:
        db.add_dues_entry(
            e["chat_id"], e["rollcall_id"], e["user_id"], e["member_name"],
            e["entry_type"], e["amount"], e["memo"],
            e["created_by_uid"], e["created_by_name"],
        )


# ── Cancel game dues ──────────────────────────────────────────────────────────

def _refuse_past_season(chat_id: int, closure: dict) -> None:
    """A new season cleared every balance, so nothing may change what a game
    from before it charged or credited."""
    if db.rollcall_predates_dues_epoch(chat_id, closure["rollcall_id"]):
        raise incorrectParameter(
            f"'{closure.get('title') or 'That game'}' was played before the current season started "
            "(/new_season), and the season reset already cleared its dues. "
            "Use /adjust_dues for a one-off correction.")


def require_cancellable(chat_id: int, rollcall_id: int) -> dict:
    """The game's closure, or raise if /cancel_game_dues must refuse it.
    Shared by the confirm card and the reversal so both say the same thing."""
    closure = db.get_game_closure(rollcall_id)
    if closure is None or closure.get("chat_id", chat_id) != chat_id:
        raise incorrectParameter(
            "That game has no dues to cancel — it was already cancelled or never "
            "settled. Check /settle_dues."
        )
    _refuse_past_season(chat_id, closure)
    return closure


@db.atomic
def cancel_game_credit(
    chat_id: int,
    rollcall_id: int,
    admin_uid: int,
    admin_name: str,
) -> dict:
    """Reverse what a closed game still charges and credits.

    Writes compensating entries so each member's balance returns to its
    pre-game value: one cancel_credit per identity for the NET of the game's
    share/adhoc/cancel_credit rows, plus a reimbursement row withdrawing any
    standing collector credit. Netting matters because an earlier,
    already-cancelled close's rows stay in the ledger. Payments already made
    become credits (the ledger faithfully records what happened). Fund
    rounding/subsidy/adhoc txns are reversed by their net too.

    Refuses a game that ended before the chat's dues epoch (/new_season):
    the season reset already cleared its balances and the game can never be
    re-closed, so cancelling would only hand everyone a new-season credit.
    """
    closure = require_cancellable(chat_id, rollcall_id)
    title = closure["title"]
    memo = f"cancelled: {title}"

    reversals: list[dict] = []
    for net in _game_nets(rollcall_id, _GAME_CHARGE_TYPES).values():
        if net["net"] == 0:
            continue
        reversals.append(dict(
            chat_id=chat_id, rollcall_id=rollcall_id, user_id=net["user_id"],
            member_name=net["member_name"], entry_type="cancel_credit",
            amount=-net["net"], memo=memo,
            created_by_uid=admin_uid, created_by_name=admin_name,
        ))
    reversed_count = len(reversals)
    withdrawals = _reimbursement_deltas(
        chat_id, rollcall_id, 0, None, None, False, memo, admin_uid, admin_name,
    )
    _write_entries(reversals + withdrawals)
    collector_credit_withdrawn = sum(e["amount"] for e in withdrawals)

    # Reverse fund transactions for this rollcall.
    # Uses a targeted rollcall-scoped query (not a chat-wide scan with a limit)
    # so cancellation is correct even on groups with thousands of transactions.
    # "adjustment" covers add_adhoc income; "penalty" entries stand independently.
    all_rc_fund_txns = db.get_fund_transactions_for_rollcall(rollcall_id)
    rc_fund_txns = [t for t in all_rc_fund_txns
                    if t["txn_type"] in ("rounding", "subsidy", "adjustment")]
    fund_net = sum(t["amount"] for t in rc_fund_txns)
    if fund_net != 0:
        db.add_fund_transaction(
            chat_id, rollcall_id, "adjustment", -fund_net,
            f"cancellation reversal: {title}", admin_uid, admin_name,
        )

    # Remove the closure row so the rollcall is eligible for re-close.
    # game_closures is metadata (not a money table) so deletion is allowed.
    # The compensating dues_entries + fund_transactions above stay as the
    # complete audit trail.
    db.delete_game_closure(rollcall_id)

    db.log_admin_action(chat_id, admin_uid, admin_name, "cancel_game_dues",
                        target_name=title)

    collector_line = (
        f"Collector's {_money.fmt(chat_id, collector_credit_withdrawn)} ground-cost credit withdrawn.\n"
        if collector_credit_withdrawn > 0 else ""
    )
    return {
        "rollcall_id": rollcall_id,
        "title": title,
        "reversed_count": reversed_count,
        "collector_credit_withdrawn": collector_credit_withdrawn,
        "fund_reversal": -fund_net,
        "announcement": (
            f"🔁 Cancelled dues for '{_esc_md(title)}': "
            f"{reversed_count} share entries reversed. "
            f"Payments already recorded remain as credits.\n"
            f"{collector_line}"
            f"Run /ef <amount> then /settle_dues to re-close with corrected figures."
        ),
    }


# ── Fund management ───────────────────────────────────────────────────────────

def log_expense(
    chat_id: int,
    amount: int,
    description: str,
    admin_uid: int,
    admin_name: str,
) -> dict:
    """Log a fund expenditure (e.g. new balls, bibs). Amount is positive (deducted)."""
    if amount <= 0:
        raise incorrectParameter("Expense amount must be positive.")
    db.add_fund_transaction(
        chat_id, None, "expense", -amount,
        description or "expense", admin_uid, admin_name,
    )
    balance = db.get_fund_balance(chat_id)
    db.log_admin_action(chat_id, admin_uid, admin_name, "log_expense", details=f"{_money.fmt(chat_id, amount)} {description}")

    return {
        "amount": amount,
        "description": description,
        "fund_balance": balance,
        "announcement": f"🏦 {FUND}: −{_money.fmt(chat_id, amount)} — {_esc_md(description)}. Now: {_money.fmt(chat_id, balance)}",
    }


def fund_topup(
    chat_id: int,
    amount: int,
    description: str,
    admin_uid: int,
    admin_name: str,
) -> dict:
    """Manually add money to the group fund (e.g. special contribution)."""
    if amount <= 0:
        raise incorrectParameter("Top-up amount must be positive.")
    db.add_fund_transaction(
        chat_id, None, "topup", amount,
        description or "manual top-up", admin_uid, admin_name,
    )
    balance = db.get_fund_balance(chat_id)
    db.log_admin_action(chat_id, admin_uid, admin_name, "fund_topup", details=f"{_money.fmt(chat_id, amount)}")

    return {
        "amount": amount,
        "description": description,
        "fund_balance": balance,
        "announcement": f"🏦 {FUND}: +{_money.fmt(chat_id, amount)} added. Now: {_money.fmt(chat_id, balance)}",
    }


def pay_lines(chat_id: int, owed_to: list[dict], indent: str = "") -> str:
    """Where to pay, for a message: "  💳 Pay ₹180 to: `x@upi`" on the same
    line for one payee, a line each for several. "" without an address."""
    known = [p for p in owed_to if p["upi"]]
    if not known:
        return ""
    if len(owed_to) == 1:
        p = known[0]
        who = f" ({_esc_md(p['receiver_name'])})" if p["receiver_name"] else ""
        return f"{indent}💳 Pay {_money.fmt(chat_id, p['amount'])} to: `{p['upi']}`{who}"
    return "".join(
        f"\n{indent}💳 {_money.fmt(chat_id, p['amount'])} → `{p['upi']}` "
        f"({_esc_md(p['receiver_name'] or ', '.join(x['label'] for x in p['parts']))})"
        for p in known)


REMIND_GAP_HOURS = 12


def last_reminded(chat_id: int):
    """When this group's last dues reminder went out (UTC, naive), or None."""
    from datetime import datetime
    try:
        return datetime.fromisoformat(db.get_system_config(f"dues_reminded:{chat_id}") or "")
    except ValueError:
        return None


def reminded_hours_ago(chat_id: int) -> float | None:
    from datetime import datetime, timezone
    last = last_reminded(chat_id)
    return None if last is None else (datetime.now(timezone.utc).replace(tzinfo=None) - last).total_seconds() / 3600


def stamp_reminded(chat_id: int) -> None:
    from datetime import datetime, timezone
    db.set_system_config(f"dues_reminded:{chat_id}",
                         datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds"))


def remind_dues(chat_id: int) -> dict:
    """The dues reminder: one post, everyone who owes tagged once, listed
    under who they pay. The tag is the one ping each person gets — no private
    message on top (owner, 2026-12-27: remind, don't spam).

    Returns {members_owed, announcement, tagged: {ids}, reach: [(id or guest
    name, text)] — people a tag can't reach (no Telegram): push/email}."""
    from identity_space import is_local_chat, is_local_user
    balances = db.get_all_dues_balances(chat_id, nonzero_only=True)
    owed = [b for b in balances if b["balance"] > 0]
    m = _money.fmt
    here = not is_local_chat(chat_id)
    tagged: set = set()

    def tag(uid: int, label: str) -> str:
        if not here or is_local_user(uid) or uid in tagged:
            return _esc_md(label)
        tagged.add(uid)
        return f"[{_esc_md(label)}](tg://user?id={uid})"
    groups: dict = {}
    reach: list = []
    for b in owed:
        uid, label = b.get("user_id"), b.get("label") or b["member_name"]
        parts = payees(chat_id, uid, b["member_name"] if uid is None else None)
        if uid is not None:
            who = tag(uid, label)
            if uid not in tagged:
                reach.append((uid, b, parts))
        else:
            who = _esc_md(label)
            reach.append((b["member_name"], b, parts))
            owner = db.get_proxy_owner_uid(chat_id, b["member_name"])
            if owner is not None and here and not is_local_user(owner) and db.is_active_chat_member(chat_id, owner):
                info = db.get_member_display_info(chat_id, owner) or {}
                who += f" (guest of {tag(owner, info.get('first_name') or 'a member')})"
        for i, p in enumerate(parts):
            if i:       # tagged once, in the first part they pay
                who = _esc_md(label)
            g = groups.setdefault((p["upi"], p["to"]), {"people": [], "sum": 0})
            g["people"].append(f"{who} {m(chat_id, p['amount'])}")
            g["sum"] += p["amount"]
    lines = [f"🔔 *Dues reminder* — {len(owed)} {'person owes' if len(owed) == 1 else 'people owe'} "
             f"{m(chat_id, sum(b['balance'] for b in owed))}"]
    for (upi, to), g in groups.items():
        lines.append("")
        lines.append(f"💳 Pay {_esc_md(to)}" + (f" · `{upi}`" if upi else ""))
        # A line per few people: a message is only ever split between lines.
        lines += [" · ".join(g["people"][i:i + 6]) for i in range(0, len(g["people"]), 6)]

    def private(b, parts) -> str:
        where = ", ".join(f"{m(chat_id, p['amount'])} to {p['to']}: {p['upi']}" for p in parts if p["upi"])
        return f"You owe {m(chat_id, b['balance'])} to the group." + (f" Pay {where}." if where else "")
    return {
        "members_owed": owed,
        "tagged": tagged,
        "reach": [(who, private(b, parts)) for who, b, parts in reach],
        "announcement": "\n".join(lines) if owed else "✅ Everyone is settled up!",
    }


# ── Backfilling pre-existing dues ────────────────────────────────────────────
# Groups adopting the bot mid-season already have balances owed from games
# played before any of this was tracked. Every other ledger writer is tied to a
# game (settle/adhoc/waive/reimburse/cancel), so there was no way to state an
# opening balance. These two functions are that missing primitive.
#
# Deliberately NO fund transaction is written here, matching mark_paid: the
# fund tracks treasury movement (game closures, expenses, top-ups) while
# dues_entries tracks who owes whom. Historic dues never passed through the
# fund, so crediting it would invent money. If a group also wants the cash it
# already collected reflected in the fund, /fund_topup is the right tool.

_ADJUST_MAX = 1_000_000  # in WHOLE currency units (money.major); a typo'd extra zero is likelier than a real 1M due


def adjust_dues(
    chat_id: int,
    token: str,
    amount: int,
    reason: str,
    admin_uid: int,
    admin_name: str,
    known_identity: int | str | None = None,
    pay_to: dict | None = None,
) -> dict:
    """Append an arbitrary balance adjustment for one member.

    pay_to: who is to be paid it ({user_id, name, upi}); None: the group.

    Positive amount = member owes more (an opening balance carried in from
    before the bot). Negative = credit them.

    Append-only: this never edits existing rows, and a mistake is corrected by
    calling again with the opposite sign — same discipline as every other
    dues writer.

    Name resolution falls back to creating the entry under the literal name
    when the token matches nobody known. That is required, not sloppy: the
    whole point of a backfill is naming people who have no ledger history and
    may not be on any current rollcall. A typo therefore creates a balance
    under a misspelling — recoverable two ways, by adjusting it back to zero,
    or by folding the misspelling into the right person in the identity merge
    panel (balances resolve across an alias group, so the merge carries the
    money over).
    """
    member, is_new_name = _adjust_whom(chat_id, token, amount, known_identity)

    memo = reason.strip() if reason and reason.strip() else "opening balance (pre-bot dues)"
    db.add_dues_entry(
        chat_id, None, member["user_id"], member["member_name"],
        "adjustment", amount, _pay_key(pay_to) + memo if pay_to else memo, admin_uid, admin_name,
    )
    db.log_admin_action(chat_id, admin_uid, admin_name, "adjust_dues",
                        target_name=member["member_name"],
                        details=f"{'+' if amount > 0 else ''}{_money.fmt(chat_id, amount)} — {memo}")

    balance = db.get_dues_balance(chat_id, user_id=member["user_id"],
                                  member_name=member["member_name"])
    return {
        "member_name": member["member_name"],
        "user_id": member["user_id"],
        "amount": amount,
        "reason": memo,
        "balance": balance,
        "is_new_name": is_new_name,
    }


def _adjust_whom(chat_id: int, token: str, amount: int, known_identity=None) -> tuple[dict, bool]:
    """(member, is this a name nobody here has) for an adjustment, or the
    refusal. The preview of an import asks the same, so it can't differ."""
    if not isinstance(amount, int) or amount == 0:
        raise incorrectParameter("Adjustment amount must be a non-zero whole number.")
    if abs(amount) > _money.major(chat_id, _ADJUST_MAX):
        raise incorrectParameter(
            f"That's over {_money.fmt(chat_id, _money.major(chat_id, _ADJUST_MAX))} — check for an extra zero. "
            f"Split it into smaller entries if it really is that large."
        )
    token = (token or "").strip()
    if not token:
        raise parameterMissing("Who is this adjustment for? Usage: /adjust_dues <name> <amount> [reason]")
    try:
        if known_identity is not None:
            return _member_for(chat_id, token, known_identity), False
        return _resolve_member(chat_id, token, dues_names=_known_proxy_names(chat_id)), False
    except incorrectParameter as exc:
        # Ambiguity is a real error (two people match) — only a clean "not
        # found" may fall through to creating a new name.
        if "not found" not in str(exc).lower():
            raise
        return _canonicalize_member(chat_id, None, token.lstrip("@").strip()), True


def _state_words(chat_id: int, balance: int) -> str:
    return (f"owes {_money.fmt(chat_id, balance)}" if balance > 0
            else f"{_money.fmt(chat_id, -balance)} in credit" if balance < 0 else "owes nothing")


def _import_receiver(chat_id: int, pay_to: str | None) -> dict | None:
    """Who a list of old balances is to be paid to: {user_id, name, label, upi},
    or None for the group. A member ("Sanat", "@sanat", "id:<user id>" for
    someone tagged) with or without their UPI, or anybody by name and UPI:
    nobody is sent to pay a name we know nothing else about."""
    words = (pay_to or "").split()
    if len(words) > 1 and words[0].lower() == "to":
        words = words[1:]
    upi = None
    if words and (_UPI_RE.match(words[-1]) if _money.upi_ok(chat_id)
                  else len(words) > 1 and re.search(r"[^@].*[@./]", words[-1])):
        upi = _payment_handle(chat_id, words.pop(), "sanat@upi")
        if not words:
            raise incorrectParameter(f"Whose UPI is {upi}? Put their name before it, e.g. Sanat {upi}. Nothing was added.")
    name = " ".join(words)
    if not upi and (not name or name.lower() in ("fund", "treasury", FUND.lower())):
        return None
    if re.fullmatch(r"id:\d+", name):
        uid = int(name[3:])
        info = db.get_member_display_info(chat_id, uid)
        if not info:
            raise incorrectParameter("The person you tagged isn't known in this group yet. Use their name and UPI ID, "
                                     "e.g. Sanat sanat@upi. Nothing was added.")
        member = {"user_id": uid, "member_name": info.get("first_name") or "Member"}
    else:
        try:
            member = _resolve_member(chat_id, name)
        except incorrectParameter as e:
            if "not found" not in str(e).lower():
                raise incorrectParameter(f"Who gets the money? {e} Nothing was added.")
            member = {"user_id": None, "member_name": name.lstrip("@")}
        if member["user_id"] is None and not upi:
            raise incorrectParameter(f"Who gets the money? {member['member_name']} isn't a member here. Tag them, or add "
                                     f"their UPI ID: {member['member_name']} sanat@upi. Nothing was added.")
    to = {"user_id": member["user_id"], "name": member["member_name"][:60], "upi": upi}
    return {**to, "label": _receiver_label(chat_id, to), "upi": _receiver_upi(chat_id, to)}


def import_preview(chat_id: int, parsed: list[dict], to: dict | None = None) -> dict:
    """What an import would do, line by line, on the balances of now:
    {entries: [{member_name, label, amount, reason, balance, after, is_new_name,
    similar, line}], total, count, check}. line: "Alice: owes ₹100 now → ₹400".
    similar: a name here that a new one may be a misspelling of. check: import
    with it, and nothing is saved unless this is still what would happen."""
    import difflib
    import hashlib
    known: dict = {}
    for n in ([m.get("first_name") for m in db.get_active_members(chat_id)]
              + [b["member_name"] for b in db.get_all_dues_balances(chat_id)] + list(_known_proxy_names(chat_id))):
        if n:
            known.setdefault(n.lower(), n)
    now: dict = {}
    out = []
    for p in parsed:
        try:
            member, is_new = _adjust_whom(chat_id, p["name"], p["amount"])
        except (incorrectParameter, parameterMissing) as e:
            raise incorrectParameter(f"Line {p['line']}: {e} Nothing was added.")
        if to and p["amount"] < 0:
            raise incorrectParameter(f"Line {p['line']}: a minus means the group owes them, so it can't be paid to "
                                     f"{to['label']}. Put it in a list without a name. Nothing was added.")
        if to and (member["user_id"] == to["user_id"] if to["user_id"] is not None
                   else member["user_id"] is None and member["member_name"].lower() == to["name"].lower()):
            raise incorrectParameter(f"Line {p['line']}: {to['label']} can't owe themselves. Nothing was added.")
        key = _identity_key(member["user_id"], member["member_name"])
        before = now[key] if key in now else _owed(chat_id, member)
        after = now[key] = before + p["amount"]
        close = difflib.get_close_matches(member["member_name"].lower(), known, 1, 0.75) if is_new else []
        label = name_of(chat_id, member)
        was, will = _state_words(chat_id, before), _state_words(chat_id, after)
        if before > 0 and after > 0:
            will = will.removeprefix("owes ")
        out.append({"member_name": member["member_name"], "label": label, "amount": p["amount"], "reason": p["reason"],
                    "balance": before, "after": after, "is_new_name": is_new,
                    "similar": known[close[0]] if close else None,
                    "line": f"{label}: {will}" if is_new and not before else f"{label}: {was} now → {will}"})
    said = json.dumps([chat_id, to and [to["user_id"], to["name"], to["upi"]], [[e["line"], e["amount"], e["reason"]] for e in out]], ensure_ascii=False)
    return {"preview": True, "entries": out, "total": sum(e["amount"] for e in out), "count": len(out),
            "to": to, "to_line": _import_to_line(to), "to_line_md": _import_to_line(to, md=True), "check": hashlib.sha256(said.encode()).hexdigest()[:12]}


def _import_to_line(to: dict | None, md: bool = False) -> str:
    """Whom the list is to be paid to; md: for Telegram, the UPI copied by a tap."""
    who = to and (_esc_md(to["label"]) if md else to["label"])
    return (f"Everyone here pays {FUND}." if to is None
            else f"Everyone here pays {who}: " + (f"`{to['upi']}`" if md else to["upi"]) if to["upi"]
            else f"Everyone here pays {who}. No UPI is saved for them yet, so people are told to ask.")


def parse_import_lines(raw: str, chat_id=None) -> list[dict]:
    """Parse a multi-line '<name> <amount> [reason]' block for import_dues.

    Split from the writer so /import_dues can offer a no-write preview using
    exactly the same parsing the real run uses — a preview that parsed
    differently would be worse than none.

    The amount is the LAST token that reads as money (money.looks_like_amount:
    a sign, a currency mark, commas, decimals) so multi-word names work
    ("Ravi Kumar 300 old dues" -> Ravi Kumar / 300 / old dues), and it is
    read in the group's currency (money.parse: "-1,200", "₹300", "$12.50").
    """
    entries: list[dict] = []
    for lineno, line in enumerate(str(raw or "").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        amt_idx = next(
            (i for i in range(len(parts) - 1, -1, -1) if _money.looks_like_amount(parts[i])),
            None,
        )
        if amt_idx is None or amt_idx == 0:
            entries.append({"line": lineno, "raw": line, "error": "expected '<name> <amount> [reason]'"})
            continue
        try:
            amount = _money.parse(chat_id, parts[amt_idx])
        except incorrectParameter as e:
            entries.append({"line": lineno, "raw": line, "error": str(e)})
            continue
        entries.append({
            "line": lineno,
            "raw": line,
            "name": " ".join(parts[:amt_idx]),
            "amount": amount,
            "reason": " ".join(parts[amt_idx + 1:]),
            "error": None,
        })
    return entries


@db.atomic
def import_dues(
    chat_id: int,
    raw: str,
    admin_uid: int,
    admin_name: str,
    preview: bool = False,
    check: str | None = None,
    pay_to: str | None = None,
) -> dict:
    """Bulk backfill: one '<name> <amount> [reason]' per line.

    All-or-nothing on PARSING (a malformed line aborts before anything is
    written, so a typo halfway down can't leave a half-applied import) and
    on writing: each line is its own append-only entry via adjust_dues, in
    one transaction — a name two members share, on line 5, leaves lines 1-4
    unwritten too, so fixing it and sending the list again charges nobody twice.

    preview=True reports what it would do (import_preview) without writing.
    pay_to: who everyone in the list is to pay ("@sanat", "Sanat sanat@upi",
    see _import_receiver); empty: the group. Their own balance doesn't change.
    check: that preview's own; if a balance, a name or a line changed since,
    or the list was already added, nothing is saved (staleAmount).
    """
    parsed = parse_import_lines(raw, chat_id)
    if not parsed:
        raise parameterMissing(
            "Nothing to import. Put one '<name> <amount> [reason]' per line "
            "under the command."
        )
    bad = [p for p in parsed if p["error"]]
    if bad:
        detail = "; ".join(f"line {p['line']}: {p['error']}" for p in bad[:5])
        raise incorrectParameter(f"Couldn't read {len(bad)} line(s) — nothing was imported. {detail}")

    to = _import_receiver(chat_id, pay_to)
    if preview or to:
        would = import_preview(chat_id, parsed, to)       # with a name, its refusals hold when saving too
    if preview:
        return would
    if check is not None and (would if to else import_preview(chat_id, parsed))["check"] != check:
        raise staleAmount("Not added: the balances changed after this list was shown, or it was added already. "
                          "Check the list again.")

    applied = []
    for p in parsed:
        applied.append(adjust_dues(chat_id, p["name"], p["amount"], p["reason"],
                                   admin_uid, admin_name, **({"pay_to": to} if to else {})))

    def money_signed(n):
        return f"{'+' if n > 0 else '−'}{_money.fmt(chat_id, abs(n))}"
    new_names = [a["member_name"] for a in applied if a["is_new_name"]]
    msg = [f"🧾 *Dues imported* — {len(applied)} entr{'y' if len(applied) == 1 else 'ies'}, "
           f"net *{_money.fmt(chat_id, sum(a['amount'] for a in applied))}*",
           "\n".join(f"  • {_esc_md(name_of(chat_id, a))} — {money_signed(a['amount'])} "
                     f"→ balance {_money.fmt(chat_id, a['balance'])}" for a in applied)]
    msg.append("\n💳 " + _import_to_line(to, md=True))
    if new_names:
        msg.append("\n_New names (no prior history): " + ", ".join(_esc_md(n) for n in new_names)
                   + "._ _Merge any misspellings in the web panel._")
    msg.append("\n_Balances only — the fund is unchanged. Use /fund\\_topup "
               "if you also want collected cash reflected in the fund._")
    return {
        "announcement": "\n".join(msg),
        "preview": False,
        "entries": applied,
        "total": sum(a["amount"] for a in applied),
        "count": len(applied),
        "new_names": new_names,
    }


# ── Shared by the Telegram settle flow and the web dues card ─────────────────
# One implementation per rule, so the two surfaces can't drift apart.

def _member_for(chat_id: int, token: str, known_identity) -> dict:
    """The member a write is for: the identity the caller already holds (a
    balances row, an IN-list row) when it has one, else resolve the name."""
    if known_identity is not None:
        if isinstance(known_identity, int):
            # The name written beside an id comes from the group's own record,
            # never from the caller: a web body's member_name is free text, and
            # the balances list shows MAX(member_name) — a stray "x" would
            # become how that member is listed.
            info = db.get_member_display_info(chat_id, known_identity) or {}
            name = (info.get("first_name") or info.get("username")
                    or (token or "").strip() or str(known_identity))
            return _canonicalize_member(chat_id, known_identity, name)
        return _canonicalize_member(chat_id, None, str(known_identity))
    return _resolve_member(chat_id, token, dues_names=_known_proxy_names(chat_id))


ENTRY_LABELS = {
    "share": "Game share", "adhoc": "Late joiner", "penalty": "Penalty",
    "penalty_late": "Late penalty", "penalty_ditch": "No-show penalty",
    "payment": "Payment", "waiver": "Waiver", "reimbursement": "Reimbursement",
    "received": "Collected from players",
    "cancel_credit": "Reversal", "adjustment": "Adjustment",
}


def memo_text(e: dict, chat_id: int | None = None) -> str:
    """A row's note without the machine key of an old balance: "June games (to
    Sanat)". Any other note as it is stored."""
    to, memo = _memo(e)
    if to is None:
        return e.get("memo") or ""
    if e.get("entry_type") != "adjustment":
        return memo
    return f"{memo} (to {_receiver_label(chat_id, to) if chat_id is not None else to['name']})"


def entry_text(e: dict, chat_id: int | None = None) -> str:
    """Plain label for one ledger row: "Penalty — late15", "Payment"… With
    chat_id, also the game it is for: "Game share, Turf on 12 Dec". The
    memo on a guest's share is a machine key (owner:<uid>:<name>) — never shown."""
    label = ENTRY_LABELS.get(e.get("entry_type"), e.get("entry_type") or "")
    memo = memo_text(e, chat_id).strip()
    if e.get("entry_type") == "penalty" and (e.get("amount") or 0) < 0:
        label = "Penalty removed"
    if e.get("entry_type") == "payment" and (e.get("amount") or 0) > 0:
        label = "Paid back"
    if e.get("entry_type") == "payment":
        memo = re.sub(f"^{_FINE}(?=,|$)", f"to {FUND} for a fine", memo)
        memo = re.sub(f"^{_TO_FUND}(?=,|$)", f"to {FUND}", memo)
    if memo and not memo.startswith("owner:") and e.get("entry_type") != "share":
        label += f" — {memo}"
    game = entry_game(chat_id, e) if chat_id is not None else None
    return f"{label}, {game}" if game else label


def entry_game(chat_id: int, e: dict) -> str | None:
    """The game a ledger row is for, as game_on names it."""
    rc = e.get("rollcall_id")
    row = (db.get_game_closure(rc) or db.get_rollcall(rc)) if rc is not None else None
    return game_on(chat_id, row.get("title"), rc) if row else None


def pay_to(chat_id: int, user_id: int | None) -> dict:
    """Where this member should pay. The game fee goes to the collector of
    the latest settled game they played (what that game's close post told
    them), else the group's payment handle; penalties/fund to the treasury
    handle when it's a different one. {game, collector_name, game_title,
    treasury} — any may be None."""
    settings = get_dues_settings(chat_id)
    game, who, title = settings.get("upi_vpa"), None, None
    if user_id is not None:
        closure = db.get_latest_closure_with_share(chat_id, user_id)
        if closure:
            game = closure.get("group_upi") or game
        if closure and closure.get("collector_upi"):
            game = closure["collector_upi"]
            who = collector_label(chat_id, closure)
            title = closure.get("title")
    treasury = settings.get("treasury_upi")
    if treasury == game:
        treasury = None
    # handle: the one address a single "pay" button / QR uses.
    return {"game": game, "collector_name": who, "game_title": title, "treasury": treasury,
            "handle": game or treasury}


def _unsettled_game_or_raise(chat_id: int, rollcall_id: int) -> dict:
    row = db.get_rollcall_in_chat(rollcall_id, chat_id)
    if row is None:
        raise duesNothingToClose("That game was not found for this group.")
    if row.get("is_cancelled"):
        raise incorrectParameter("That game was cancelled — there's nothing to settle.")
    if row.get("is_active"):
        raise incorrectParameter("That game is still open — end it first, or set its fee with /ef.")
    if db.get_game_closure(rollcall_id) is not None:
        raise duesGameAlreadyClosed(
            f"'{row.get('title') or 'That game'}' is already settled. "
            "Use /cancel_game_dues to reverse it first.")
    if db.rollcall_predates_dues_epoch(chat_id, rollcall_id):
        raise incorrectParameter(
            f"'{row.get('title') or 'That game'}' was played before the current season "
            "(/new_season) — it can't be settled now. Use /adjust_dues for a one-off.")
    return row


def set_game_fee(chat_id: int, rollcall_id: int, fee: str,
                 admin_uid: int, admin_name: str) -> dict:
    """Give an ended, unsettled game its ground cost — /ef only reaches open
    rollcalls, so a game that ended without a fee could never be settled."""
    from services.common import cap_text
    from services.settings import require_readable_fee
    row = _unsettled_game_or_raise(chat_id, rollcall_id)
    fee = (fee or "").strip()
    cap_text(fee, "fee")
    if require_readable_fee(fee, chat_id) is None:
        raise parameterMissing("Enter the ground cost, e.g. 1200.")
    db.update_rollcall(rollcall_id, event_fee=fee)
    db.log_admin_action(chat_id, admin_uid, admin_name, "event_fee",
                        target_name=row.get("title") or "", details=fee)
    return {"rollcall_id": rollcall_id, "event_fee": fee,
            "ground_cost": _parse_ground_cost(fee, chat_id)}


def unsettled_games(chat_id: int) -> list[dict]:
    """Ended, unsettled games, newest first — what a settle card offers."""
    out = []
    for g in db.get_unsettled_rollcalls(chat_id):
        out.append({"rollcall_id": g["id"], "title": game_name(chat_id, g.get("title"), g["id"]),
                    "ended_at": str(g.get("ended_at") or "")[:16] or None,
                    "ground_cost": _parse_ground_cost(g.get("event_fee"), chat_id)})
    return out


def game_preview(chat_id: int, rollcall_id: int, subsidy: int = 0) -> dict:
    """Everything a settle card shows for one ended, unsettled game, by id:
    the split, whether the fee is missing, the players (penalty step and
    collector picker), the staged collector, and whether the no-show review
    is still open."""
    row = _unsettled_game_or_raise(chat_id, rollcall_id)
    step = get_dues_settings(chat_id)["dues_round_step"]
    ground_cost = _parse_ground_cost(row.get("event_fee"), chat_id)
    members = _in_list_from_db(rollcall_id)
    in_count = len(members)
    fund_balance = db.get_fund_balance(chat_id)
    max_subsidy = max(0, min(ground_cost, fund_balance))
    subsidy = max(0, min(int(subsidy or 0), max_subsidy))
    per_head = remainder = 0
    if ground_cost > 0 and in_count > 0:
        per_head, remainder = compute_shares(ground_cost, subsidy, in_count, step)
    review_open = bool(manager.get_ghost_tracking_enabled(chat_id) and not row.get("absent_marked"))
    from services import players
    came = players.added(rollcall_id)

    def added_key(m):
        key = players.key_of({"user_id": m["user_id"], "proxy_name": None if m["user_id"] is not None else m["member_name"]})
        return key if key in came else None
    return {
        "rollcall_id": rollcall_id,
        "title": game_name(chat_id, row.get("title"), rollcall_id),
        "ground_cost": ground_cost,
        "needs_fee": ground_cost <= 0,
        "in_count": in_count,
        "subsidy": subsidy,
        "max_subsidy": max_subsidy,
        "per_head": per_head,
        "remainder": remainder,
        "fund_balance": fund_balance,
        "collector_uid": row.get("collector_uid"),
        "collector_name": collector_label(chat_id, row),
        "collector_paid_ground": bool(row.get("collector_paid_ground")),
        # Where each part will be paid (the settle cards' two short lines).
        "pay_to": pay_addresses(chat_id, row.get("collector_upi") if row.get("collector_uid") else None),
        "collector_upi": row.get("collector_upi") if row.get("collector_uid") else None,
        "review_open": review_open,
        # came: put on the list after the game (services/players), can be undone.
        "players": [{"user_id": m["user_id"], "member_name": m["member_name"], "label": name_of(chat_id, m), "came": added_key(m)} for m in members],
        "penalties": [{**{k: p[k] for k in ("user_id", "member_name", "tier", "amount")}, "label": name_of(chat_id, p)}
                      for p in standing_penalties(chat_id, rollcall_id)],
        # Not IN, but can be added to the penalty list by hand.
        "others": [{"user_id": o["user_id"], "member_name": o["member_name"], "label": o["label"], "guest": o["user_id"] is None}
                   for o in penalty_addable(chat_id, rollcall_id)],
    }


def ledger_key(chat_id: int, user_id, member_name: str) -> tuple:
    """Who a person is in the ledger — a guest name merged with a member is
    that member, as mark_penalty files it."""
    m = _canonicalize_member(chat_id, user_id, member_name)
    return _identity_key(m["user_id"], m["member_name"])


def standing_penalties(chat_id: int, rollcall_id: int) -> list[dict]:
    """The penalties one game still charges: [{key, user_id, member_name,
    tier, amount}]. Rows are never edited, so it is the sum per person and
    tier (taking one off writes the opposite row). A person is who they are
    NOW: someone renamed or merged after being charged was not recognised, so
    saving the list again charged them twice."""
    from services.account_merge import resolve_merged
    nets: dict = {}
    for e in db.get_dues_entries_for_rollcall(rollcall_id):
        if e.get("entry_type") != "penalty" or e.get("chat_id") != chat_id:
            continue
        who = _canonicalize_member(chat_id, None if e.get("user_id") is None else resolve_merged(e["user_id"]),
                                   e.get("member_name") or "")
        key = _identity_key(who["user_id"], who["member_name"])
        slot = nets.setdefault((key, e.get("memo") or ""), {
            "key": key, "user_id": who["user_id"], "tier": e.get("memo") or "", "amount": 0})
        slot["member_name"] = who["member_name"]
        slot["amount"] += e["amount"]
    return [n for n in nets.values() if n["amount"] > 0]


def penalty_addable(chat_id: int, rollcall_id: int, limit: int = 300) -> list[dict]:
    """People not IN for this game an admin may add to its penalty list: who
    ended OUT first (a late drop-out), then members (latest seen first), then
    the group's other guests. [{user_id, member_name, _identity, was_out,
    label, _key}]"""
    from services.identity import get_canonical_map
    links = get_canonical_map(chat_id)      # one query, not one per person

    def key_of(r) -> tuple:                 # ledger_key's answer
        if r.get("proxy_name") is None:
            return ("u", r["user_id"])
        c = links.get(r["proxy_name"].lower()) or {"kind": "proxy", "proxy_name": r["proxy_name"]}
        return ("u", c["user_id"]) if c["kind"] == "user" else _identity_key(None, c["proxy_name"])
    seen = {key_of(r) for r in db.get_rollcall_in_users(rollcall_id)}
    rows = []
    for r in (list(db.get_rollcall_out_users(rollcall_id)) + list(db.get_active_members(chat_id))
              + [{"proxy_name": n} for n in db.get_all_proxy_names(chat_id)]):
        guest = r.get("proxy_name") is not None
        name = r["proxy_name"] if guest else (r.get("first_name") or r.get("username") or str(r["user_id"]))
        key = key_of(r)
        if key in seen:
            continue
        seen.add(key)
        rows.append({**r, "user_id": None if guest else r["user_id"], "member_name": name,
                     "_identity": name if guest else r["user_id"], "was_out": True, "_key": key})
        if len(rows) >= limit:
            break
    return [{**r, "label": name_of(chat_id, r)} for r in rows]


@db.atomic
def drop_penalty(chat_id: int, rollcall_id: int, tier_name: str, user_id, member_name: str,
                 actor_uid: int, actor_name: str) -> dict:
    """Take one person's penalty off an unsettled game: the opposite dues and
    fund rows for exactly what stands. A late tier also takes the late mark
    off; the no-show tier takes the no-show off while the game's review is
    open (after it, the review decided who came). Returns {member_name,
    tier_name, amount, no_show_removed}."""
    row = _unsettled_game_or_raise(chat_id, rollcall_id)
    key = ledger_key(chat_id, user_id, member_name)
    standing = standing_penalties(chat_id, rollcall_id)
    hit = next((p for p in standing if p["key"] == key and p["tier"].lower() == tier_name.strip().lower()), None)
    if hit is None:
        raise incorrectParameter(f"{member_name} has no '{tier_name}' penalty for this game.")
    db.add_dues_entry(chat_id, rollcall_id, hit["user_id"], hit["member_name"], "penalty",
                      -hit["amount"], hit["tier"], actor_uid, actor_name)
    db.add_fund_transaction(chat_id, rollcall_id, "penalty", -hit["amount"],
                            f"{hit['member_name']} — {hit['tier']} removed", actor_uid, actor_name)
    db.log_admin_action(chat_id, actor_uid, actor_name, "remove_penalty", target_name=hit["member_name"],
                        details=f"{hit['tier']} {_money.fmt(chat_id, hit['amount'])}")

    tiers = {t["name"]: t for t in db.get_penalty_tiers(chat_id)}
    left = [tiers.get(p["tier"]) or {} for p in standing if p["key"] == key and p is not hit]
    tier = tiers.get(hit["tier"]) or {}
    from services import ghost as ghost_svc
    from services import late_arrivals as late_svc
    # Marks sit under the name the person played as, which may be a guest
    # name merged with the one in the ledger.
    played_as = [i for i in ((r["proxy_name"] if r.get("proxy_name") is not None else r.get("user_id"))
                             for r in ghost_svc.candidates(rollcall_id))
                 if ledger_key(chat_id, i if isinstance(i, int) else None, str(i)) == key]
    no_show_removed = False
    if tier.get("is_ditch"):
        if not row.get("absent_marked") and not any(t.get("is_ditch") for t in left):
            no_show_removed = any([ghost_svc.unmark(chat_id, rollcall_id, i) for i in played_as])
    elif (not tier or tier.get("late_minutes_threshold") is not None) and not any(
            t.get("late_minutes_threshold") is not None for t in left):     # not tier: deleted since
        for i in played_as:
            late_svc.set_late(chat_id, rollcall_id, user_id=i if isinstance(i, int) else None,
                              proxy_name=None if isinstance(i, int) else i, late=False, marked_by=actor_uid)
    return {"member_name": hit["member_name"], "tier_name": hit["tier"], "amount": hit["amount"],
            "no_show_removed": no_show_removed}


def save_penalties(chat_id: int, rollcall_id: int, wanted: list, actor_uid: int, actor_name: str) -> dict:
    """What the penalty screens save (Telegram and web): one game's penalties
    for the people changed, in one go. wanted: [(member as charge_tier takes
    it, tier name or None)] — the one penalty each should have now; whatever
    else they have for this game comes off first. Saving the same thing twice
    changes nothing.

    The no-show penalty is also the no-show while the game's review is open
    (services.ghost.recorded). Returns {added: [(tier, names)], removed:
    [(tier name, name)], errors: [(name, exc)], no_shows: {identity…},
    announcement: one post for all of it, None when nothing changed}."""
    from services import ghost as ghost_svc
    tiers = {t["name"].lower(): t for t in db.get_penalty_tiers(chat_id)}
    row = db.get_rollcall_in_chat(rollcall_id, chat_id) or {}
    review_open = bool(manager.get_ghost_tracking_enabled(chat_id) and not row.get("absent_marked"))
    has: dict = {}
    for p in standing_penalties(chat_id, rollcall_id):
        has.setdefault(p["key"], []).append(p["tier"])
    add: dict = {}
    added, removed, errors, no_shows, kept = [], [], [], set(), {}
    for m, want in wanted:
        ident = m.get("_identity")
        name = m.get("label") or m["member_name"]
        uid = ident if isinstance(ident, int) else None
        now = has.get(ledger_key(chat_id, uid, m["member_name"]), [])
        tier = tiers.get(want.strip().lower()) if want else None
        if want and tier is None:
            errors.append((m["member_name"], incorrectParameter(f"the penalty “{want}” was deleted")))
            continue
        try:        # off before on: never both, and the old one stands if this fails
            for t in now:
                if tier is None or t != tier["name"]:
                    drop_penalty(chat_id, rollcall_id, t, uid, m["member_name"], actor_uid, actor_name)
                    removed.append((t, name))
                    kept[name] = _canonicalize_member(chat_id, uid, m["member_name"])
        except Exception as exc:
            errors.append((m["member_name"], exc))
            continue
        if tier is not None and tier["name"] not in now:
            add.setdefault(tier["name"], []).append(m)
    for t, members in add.items():
        tier = tiers[t.lower()]
        res = charge_tier(chat_id, rollcall_id, t, members, actor_uid, actor_name)
        errors += res["errors"]
        if not res["applied"]:
            continue
        charged = [members[i] for i in res["applied"]]
        added.append((tier, [m.get("label") or m["member_name"] for m in charged]))
        if tier.get("is_ditch") and review_open:
            # Who was IN or dropped out. Someone added who never voted has no
            # place in this game's record: charged only.
            rows = ghost_svc.candidates(rollcall_id)
            who = {r["proxy_name"] if r.get("proxy_name") is not None else r.get("user_id") for r in rows}
            who &= {m["_identity"] for m in charged if m.get("_identity") is not None}
            if who:
                ghost_svc.apply_marking(chat_id, rollcall_id, who, rows)
                no_shows |= who
    lines = []
    if added or removed:
        lines.append(f"⚠️ *Penalties* — {_esc_md(game_name(chat_id, row.get('title'), rollcall_id))}")
        for tier, names in added:
            lines.append(f"{'🔴' if tier.get('is_ditch') else '🟡'} *{_esc_md(tier['name'])}* "
                         f"{_money.fmt(chat_id, tier['amount'])}: {', '.join(_esc_md(n) for n in names)}"
                         + (" (no-show recorded)" if tier.get("is_ditch") and no_shows else ""))
        if removed:
            lines.append("↩️ Taken off: " + ", ".join(f"{_esc_md(n)} ({_esc_md(t)})" for t, n in removed))
        # They had paid it already: say so, or the credit looks like a mistake.
        # Read now, after any new penalty was charged.
        lines += [f"💳 {_esc_md(n)} is now {_money.fmt(chat_id, -bal)} in credit — it comes off the next game"
                  for n, bal in ((n, _owed(chat_id, who)) for n, who in kept.items()) if bal < 0]
        fund = pay_addresses(chat_id)["fund"]
        if added and fund:
            lines.append(f"🏦 Fines go to {FUND}: `{fund}`")
    return {"added": added, "removed": removed, "errors": errors, "no_shows": no_shows,
            "announcement": "\n".join(lines) or None}


def charge_tier(chat_id: int, rollcall_id: int, tier_name: str, members: list[dict],
                actor_uid: int, actor_name: str) -> dict:
    """Charge one penalty tier to several players of one game — the penalty
    panel's Apply and the web settle card's penalty step. members:
    [{member_name, _identity (uid or guest name), was_out?}]. A late tier is
    also the late-arrival record stats read (not for a late drop-out, who
    never arrived). Ghost side effects stay with the caller (no-show review).
    Returns {applied: [index…], names: […], errors: [(member_name, exc)…]}."""
    tier = db.get_penalty_tier(chat_id, tier_name)
    if tier is None:
        raise incorrectParameter(f"Penalty tier '{tier_name}' not found. Use /penalties to see defined tiers.")
    if db.get_game_closure(rollcall_id) is not None:
        raise duesGameAlreadyClosed(
            "This game is already settled — no more penalties can be added to it.")
    applied, names, errors = [], [], []
    charged = {p["key"] for p in standing_penalties(chat_id, rollcall_id) if p["tier"] == tier["name"]}
    for i, m in enumerate(members):
        try:
            ident = m.get("_identity")
            if ident is not None and ledger_key(
                    chat_id, ident if isinstance(ident, int) else None, str(ident)) in charged:
                raise incorrectParameter(f"already has the '{tier['name']}' penalty for this game")
            mark_penalty(chat_id, tier["name"], m["member_name"], actor_uid, actor_name,
                         rollcall_id=rollcall_id, known_identity=m.get("_identity"))
            applied.append(i)
            names.append(name_of(chat_id, {**m, "user_id": m["_identity"] if isinstance(m.get("_identity"), int) else None}))
        except Exception as exc:
            errors.append((m["member_name"], exc))
    if not tier.get("is_ditch") and tier.get("late_minutes_threshold") is not None:
        from services import late_arrivals as late_svc
        from services import ghost as ghost_svc
        no_shows = ghost_svc.recorded(rollcall_id)
        played = {r["proxy_name"] if r.get("proxy_name") is not None else r["user_id"]
                  for r in db.get_rollcall_in_users(rollcall_id)}
        for i in applied:
            ident = members[i].get("_identity")
            # A late drop-out or a recorded no-show never arrived: a late
            # tier on them is a penalty, not a late arrival.
            if ident not in played or ident in no_shows:
                continue
            late_svc.set_late(chat_id, rollcall_id,
                              user_id=ident if isinstance(ident, int) else None,
                              proxy_name=None if isinstance(ident, int) else ident,
                              late=True, marked_by=actor_uid)
    return {"tier": tier, "applied": applied, "names": names, "errors": errors}
