"""Every "you're late" GIF (services/late_arrivals.LATE_GIFS) is still a GIF
at its URL — Telegram fetches them itself, so a link that died would quietly
turn the post into plain text. Network check: run with LIVE_GIF_CHECK=1
(skipped otherwise, so CI never depends on GIPHY/Tenor being up)."""
import os
import sys
import urllib.request

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "rollCall"))


@pytest.mark.skipif(os.environ.get("LIVE_GIF_CHECK") != "1", reason="network check: LIVE_GIF_CHECK=1")
def test_every_late_gif_is_a_gif():
    import ast
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[1] / "rollCall" / "services" / "late_arrivals.py"
    tree = ast.parse(src.read_text())
    urls = next(ast.literal_eval(n.value) for n in tree.body
                if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "LATE_GIFS")
    for url in urls:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            head = r.read(6)
            assert r.status == 200, url
            assert head in (b"GIF89a", b"GIF87a"), f"{url} is not a GIF any more"
            assert int(r.headers.get("Content-Length") or 0) < 20 * 1024 * 1024, url
