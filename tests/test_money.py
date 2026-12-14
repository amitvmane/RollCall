"""rollCall/money.py — one currency per group, exact whole-number amounts.

Pins the decimals of every currency (stored amounts depend on them: changing
INR to 2 would re-read every rupee ever recorded as paise), the reading and
showing rules, and a ratchet: no amount is formatted with a bare "₹" again —
it goes through money.fmt (Python) or _money() (web page), or a dollar group
would see rupees.
"""
import os
import pathlib
import re
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "rollCall"))
import money  # noqa: E402
from exceptions import incorrectParameter  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _in(code):
    return patch.object(money, "currency_of", return_value=code)


def test_decimals_are_pinned():
    assert {c: v[1] for c, v in money.CURRENCIES.items()} == {
        "INR": 0, "USD": 2, "EUR": 2, "GBP": 2, "AUD": 2, "CAD": 2, "NZD": 2, "SGD": 2,
        "AED": 2, "CHF": 2, "ZAR": 2, "JPY": 0, "LKR": 0, "NPR": 0, "PKR": 0, "BDT": 0}
    assert money.DEFAULT == "INR"


def test_inr_shows_exactly_as_before():
    with _in("INR"):
        assert [money.fmt(1, a) for a in (300, -50, 0, 1200)] == ["₹300", "₹-50", "₹0", "₹1200"]


def test_cents():
    with _in("USD"):
        assert [money.fmt(1, a) for a in (1250, 5, -75, 100000, 0)] == [
            "$12.50", "$0.05", "$-0.75", "$1000.00", "$0.00"]
        assert money.scale(1) == 100 and money.major(1, 10) == 1000


@pytest.mark.parametrize("code,text,want", [
    ("INR", "300", 300), ("INR", "₹1,200", 1200), ("INR", "Rs. 1,20,000", 120000),
    ("INR", "-50", -50), ("INR", "+75", 75), ("INR", "300.00", 300), ("INR", "₹-50", -50),
    ("USD", "12.5", 1250), ("USD", "$12.50", 1250), ("USD", "1,200.05", 120005),
    ("USD", "-0.75", -75), ("USD", "USD 7", 700), ("EUR", "€7.50", 750),
    ("JPY", "¥500", 500),
])
def test_parse(code, text, want):
    with _in(code):
        assert money.parse(1, text) == want


@pytest.mark.parametrize("code,text,says", [
    ("INR", "300.50", "whole amount in INR"),
    ("USD", "12.505", "at most 2 decimals"),
    ("USD", "12,5", "commas"),
    ("INR", "abc", "must be a number"),
    ("INR", "", "must be a number"),
])
def test_parse_refuses_with_a_reason(code, text, says):
    with _in(code), pytest.raises(incorrectParameter, match=says):
        money.parse(1, text)


def test_looks_like_amount():
    assert all(money.looks_like_amount(t) for t in ("300", "-50", "₹1,200", "$12.50", "+75", "Rs.300"))
    assert not any(money.looks_like_amount(t) for t in ("Ravi", "late", "2nd", "", "1.2k"))


def test_typical_sizes():
    assert money.typical_for("INR", 50) == 50
    assert money.typical_for("USD", 50) == 500       # $5
    assert money.typical_for("USD", 200) == 2000     # $20
    assert money.typical_for("JPY", 50) == 500       # ¥500
    assert money.default_step("INR") == 10 and money.default_step("USD") == 100


def test_upi_is_inr_only():
    with _in("INR"):
        assert money.upi_ok(1)
    with _in("EUR"):
        assert not money.upi_ok(1)


# ── Ratchet ─────────────────────────────────────────────────────────────────

_PY_RUPEE_AMOUNT = re.compile(r"₹\{")              # f"₹{amount}"
_JS_RUPEE_AMOUNT = re.compile(r"₹\$\{")            # `₹${amount}`


def test_no_amount_is_formatted_with_a_bare_rupee():
    offenders = []
    for path in (ROOT / "rollCall").rglob("*.py"):
        if path.name in ("money.py",):
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _PY_RUPEE_AMOUNT.search(line):
                offenders.append(f"{path.relative_to(ROOT)}:{n}")
    for rel in ("rollCall/api/web/app.js", "rollCall/api/portal/app.js"):
        for n, line in enumerate((ROOT / rel).read_text(encoding="utf-8").splitlines(), 1):
            if _JS_RUPEE_AMOUNT.search(line):
                offenders.append(f"{rel}:{n}")
    assert not offenders, (
        "Amounts formatted with a bare ₹ — a group in another currency would see rupees. "
        "Use money.fmt(chat_id, amount) / _money(n) on the web:\n  " + "\n  ".join(offenders))


def test_as_number_for_files():
    from decimal import Decimal
    with _in("INR"):
        assert money.as_number(1, -40) == -40 and isinstance(money.as_number(1, -40), int)
    with _in("USD"):
        assert str(money.as_number(1, 3100)) == "31.00" and money.as_number(1, -5) == Decimal("-0.05")
