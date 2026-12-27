"""Money: one currency per group, every amount an exact whole number.

A group's currency is `chats.currency` (an ISO code, 'INR' by default, so
every group from before this existed reads exactly as it did). Amounts are
stored everywhere — the append-only ledger, fund, penalty tiers, round step
— as whole numbers of the currency's SMALLEST unit this app uses:

    INR  paise        (since 2026-12-27: ₹171.43 is stored as 17143)
    USD  cents        (decimals 2: $12.50 is stored as 1250)
    JPY  whole yen    (decimals 0)

So arithmetic stays exact (no 0.1 + 0.2). Only the edges convert: parse()
reads what people type, fmt() shows an amount.

Rupees were whole until 2026-12-27, and those rows are never edited (the
ledger is append-only). `chats.paise` = 1 marks a group that counts in paise;
every money row it writes carries `paise` = 1 too, and db.py reads a ₹ row
without that mark as whole rupees (×100). So ₹300 recorded before is still
the stored 300, still ₹300, and adds up with ₹171.43 recorded after.

Never change a currency's decimals below once groups use it: their stored
integers would be read at a different scale. tests/test_money.py pins them.
A group's currency can be changed only while it has no money on record
(dues entries, fund transactions) — see services/dues.set_currency.
"""
from __future__ import annotations

import re
import time

from exceptions import incorrectParameter

# code: (symbol, decimals, default rounding step in MAJOR units)
CURRENCIES: dict[str, tuple[str, int, int]] = {
    "INR": ("₹", 0, 10),
    "USD": ("$", 2, 1),
    "EUR": ("€", 2, 1),
    "GBP": ("£", 2, 1),
    "AUD": ("A$", 2, 1),
    "CAD": ("C$", 2, 1),
    "NZD": ("NZ$", 2, 1),
    "SGD": ("S$", 2, 1),
    "AED": ("AED ", 2, 5),
    "CHF": ("CHF ", 2, 1),
    "ZAR": ("R", 2, 10),
    "JPY": ("¥", 0, 100),
    "LKR": ("Rs ", 0, 100),
    "NPR": ("Rs ", 0, 100),
    "PKR": ("Rs ", 0, 100),
    "BDT": ("৳", 0, 10),
}
DEFAULT = "INR"

# New groups count ₹ in paise, and older ones do from the first start with
# this code (db._start_paise). Off only in the test suites written in whole rupees.
EXACT = True

_cache: dict[int, tuple[float, str, bool]] = {}
_TTL = 60.0


def _group(chat_id) -> tuple[str, bool]:
    """(currency code, counts in paise), cached a minute; set_currency clears it."""
    try:
        key = int(chat_id)
    except (TypeError, ValueError):
        return DEFAULT, False
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < _TTL:
        return hit[1], hit[2]
    try:
        import db
        row = db.get_or_create_chat(key) or {}
        code = str(row.get("currency") or DEFAULT).upper()
        if code not in CURRENCIES:
            code = DEFAULT
        paise = row.get("paise") == 1
    except Exception:
        # Never guess a scale while the last known one is at hand, and
        # never remember a guess.
        return (hit[1], hit[2]) if hit else (DEFAULT, False)
    _cache[key] = (time.monotonic(), code, paise)
    return code, paise


def currency_of(chat_id) -> str:
    """The group's currency code."""
    return _group(chat_id)[0]


def in_paise(chat_id) -> bool:
    """A ₹ group whose amounts are paise (all of them, outside old tests)."""
    return currency_of(chat_id) == "INR" and _group(chat_id)[1]


def old_row_scale(chat_id) -> int:
    """What a money row without the `paise` mark is multiplied by when read."""
    return 100 if in_paise(chat_id) else 1


def forget(chat_id) -> None:
    _cache.pop(int(chat_id), None)


def decimals(chat_id) -> int:
    return 2 if in_paise(chat_id) else CURRENCIES[currency_of(chat_id)][1]


def scale(chat_id) -> int:
    """Smallest units per whole unit: 100 for INR and USD, 1 for JPY."""
    return 10 ** decimals(chat_id)


def symbol(chat_id) -> str:
    return CURRENCIES[currency_of(chat_id)][0]


def meta(chat_id) -> dict:
    """For API responses and the web page: how to read this group's amounts."""
    code = currency_of(chat_id)
    return {"code": code, "symbol": CURRENCIES[code][0], "decimals": decimals(chat_id)}


def default_step(code: str, exact: bool = False) -> int:
    """The rounding step a group in this currency starts with, stored units.
    exact: ₹ counted in paise — no rounding, each share to the paisa."""
    if exact and code == "INR":
        return 1
    sym, dec, step_major = CURRENCIES[code]
    return step_major * 10 ** dec


def typical(chat_id, inr_amount: int) -> int:
    """An amount sized like `inr_amount` rupees, in this group's currency and
    stored units — for presets and defaults (subsidy buttons, penalty tiers).
    Scaled by the currency's rounding step relative to INR's ₹10: ₹50 → $5
    (500 cents), ¥500. INR returns inr_amount unchanged."""
    code = currency_of(chat_id)
    return typical_for(code, inr_amount, decimals(chat_id))


def typical_for(code: str, inr_amount: int, dec: int | None = None) -> int:
    _sym, own_dec, step_major = CURRENCIES[code]
    dec = own_dec if dec is None else dec
    whole = max(1, round(inr_amount * step_major / CURRENCIES["INR"][2]))
    return whole * 10 ** dec


def major(chat_id, whole: int) -> int:
    """A whole-unit constant (₹10, $1) in this group's stored units."""
    return int(whole) * scale(chat_id)


def number(chat_id, amount) -> str:
    """The amount without a symbol: '300', '-50', '12.50', '-0.75'."""
    amount = int(amount or 0)
    dec = decimals(chat_id)
    if dec == 0:
        return str(amount)
    sign = "-" if amount < 0 else ""
    whole, frac = divmod(abs(amount), 10 ** dec)
    if frac == 0 and currency_of(chat_id) == "INR":     # ₹300, not ₹300.00
        return f"{sign}{whole}"
    return f"{sign}{whole}.{frac:0{dec}d}"


def as_number(chat_id, amount):
    """The amount as a NUMBER in whole units, for files (CSV): an int for
    currencies without decimals (₹300 → 300, exactly as before), a Decimal
    with the currency's places otherwise ($12.50 → Decimal('12.50')). A
    number, not text, so the formula-injection guard leaves "-40" alone."""
    from decimal import Decimal
    amount = int(amount or 0)
    dec = decimals(chat_id)
    if dec and amount % 10 ** dec == 0 and currency_of(chat_id) == "INR":
        return amount // 10 ** dec
    return amount if dec == 0 else Decimal(amount).scaleb(-dec).quantize(Decimal(1).scaleb(-dec))


def fmt(chat_id, amount) -> str:
    """'₹300', '$12.50' — symbol then number, the shape every money line used
    ('₹-50' for a negative, as before; callers that word a credit pass abs)."""
    return symbol(chat_id) + number(chat_id, amount)


# ── Reading what people type ────────────────────────────────────────────────

_MARKS = re.compile(r"(?i)^(?:rs\.?|inr|usd|eur|gbp|aud|cad|nzd|sgd|aed|chf|zar|jpy|lkr|npr|pkr|bdt|[₹$€£¥৳]|[acs]\$|nz\$)\s*")
_NUM = re.compile(r"^\d+(?:,\d+)*(?:\.\d+)?$")
_GROUPING = re.compile(r"^(?:\d{1,3}(?:,\d{3})+|\d{1,2}(?:,\d{2})*,\d{3})$")


def _strip(text: str) -> tuple[str, str]:
    t = str(text or "").strip()
    sign = ""
    if t and t[0] in "+-−":
        sign, t = ("-" if t[0] in "-−" else ""), t[1:].strip()
    t = _MARKS.sub("", t)
    if t and t[0] in "+-−" and not sign:     # "₹-50"
        sign, t = ("-" if t[0] in "-−" else ""), t[1:].strip()
    return sign, t


def looks_like_amount(text) -> bool:
    """A token that reads as money (any precision) — for finding the amount
    in '<name> <amount> [reason]'."""
    _sign, t = _strip(text)
    return bool(t) and bool(_NUM.match(t))


def parse(chat_id, text, *, what: str = "Amount") -> int:
    """What someone typed → stored units. Accepts a sign, the currency mark
    (₹, Rs, $, €, …, or the code), thousands commas (1,200 or 1,20,000) and
    up to the currency's decimals ('12.5' → 1250 in USD). Refuses anything
    else with a message that says what this group accepts."""
    code = currency_of(chat_id)
    sym, dec = CURRENCIES[code][0], decimals(chat_id)
    sign, t = _strip(text)
    example = "300" if dec == 0 else "12.50"
    if not t or not _NUM.match(t):
        raise incorrectParameter(f"{what} must be a number, e.g. {sym}{example}.")
    whole, _, frac = t.partition(".")
    if "," in whole:
        if not _GROUPING.match(whole):
            raise incorrectParameter(f"{what}: '{text}' — check the commas (e.g. 1,200).")
        whole = whole.replace(",", "")
    frac = frac.rstrip("0") if frac else ""
    if len(frac) > dec:
        if dec == 0:
            raise incorrectParameter(
                f"{what} must be a whole amount in {code} — '{text}' has a decimal part.")
        raise incorrectParameter(f"{what} can have at most {dec} decimals in {code} — '{text}'.")
    value = int(whole) * 10 ** dec + (int(frac.ljust(dec, "0")) if dec else 0)
    return -value if sign == "-" else value


def upi_ok(chat_id) -> bool:
    """UPI is India's payment rail: offered only to INR groups."""
    return currency_of(chat_id) == "INR"
