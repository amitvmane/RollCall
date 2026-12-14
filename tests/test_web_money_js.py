"""The web page's money helpers (_money / _moneyIn in api/web/app.js) agree
with rollCall/money.py: INR whole rupees as before, cents for USD, decimals
refused beyond the currency's, no floating-point drift (19.99 → 1999).
Runs the real functions under Node; skipped where Node isn't installed."""
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_web_money_helpers():
    out = subprocess.run(
        ["node", str(ROOT / "tests" / "js" / "money_check.js"), str(ROOT / "rollCall" / "api" / "web" / "app.js")],
        capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and "all web money checks passed" in out.stdout, out.stdout + out.stderr
