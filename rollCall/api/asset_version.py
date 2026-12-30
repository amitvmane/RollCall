"""Version-stamped JS/CSS links, so Cloudflare can serve them without asking us.

Every page view used to cost a round trip through the tunnel to this server
for each script and stylesheet: they were served `no-cache` (see
security_headers._should_revalidate — the fix for a stale tokens.css), so the
edge revalidated every one, 1.1–1.4 s each, before the page could draw.

The pages we serve now name each local asset with a hash of its content
(`/web/app.js?v=3f2a9c1b04`). A stamped URL can never mean different bytes,
so it is served `immutable` for a year and the edge answers it on its own; a
deploy that changes a file changes its stamp, and the HTML (still `no-cache`)
names the new one. Unstamped requests, and a stamp that is not the file's
current one, keep the old revalidate behaviour — a stale stamp must never pin
today's bytes under yesterday's name for a year.

Hashes are computed once per file per process (files only change on deploy,
which restarts the process).
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

_API_DIR = Path(__file__).parent

# URL prefix → directory it is served from (the StaticFiles mounts in main.py).
_ROOTS = {
    "/web/": _API_DIR / "web",
    "/shared/": _API_DIR / "shared",
    "/portal/": _API_DIR / "portal",
    "/help/": _API_DIR / "help",
}

# The service worker must never be cached: browsers update it only by
# re-fetching its own URL, and app.js registers it unstamped.
_NEVER = {"/web/sw.js"}

_hashes: dict[str, str] = {}


def _file_for(path: str) -> Path | None:
    if path in _NEVER or not path.endswith((".js", ".css")):
        return None
    for prefix, root in _ROOTS.items():
        if path.startswith(prefix):
            rel = path[len(prefix):]
            # Canonical paths only: "/web//app.js" (StaticFiles serves it)
            # or "." / ".." segments must not each become a new entry.
            if not rel or any(p in ("", ".", "..") for p in rel.split("/")):
                return None
            f = root / rel
            return f if f.is_file() else None
    return None


def stamp_for(path: str) -> str | None:
    """The content stamp for a served asset path, or None when it has none."""
    # Only real files are remembered — never a miss — so the table is
    # bounded by the files on disk, whatever URLs strangers request.
    h = _hashes.get(path)
    if h is None:
        f = _file_for(path)
        if f is None:
            return None
        h = _hashes[path] = hashlib.sha256(f.read_bytes()).hexdigest()[:10]
    return h


_LINK = re.compile(r'(\b(?:src|href)=")(/(?:web|shared|portal|help)/[^"?#]+\.(?:js|css))(")')


def stamp_html(html: str) -> str:
    """Add ?v=<stamp> to every local JS/CSS link in a page we serve."""
    def sub(m: re.Match) -> str:
        v = stamp_for(m.group(2))
        return m.group(0) if v is None else f"{m.group(1)}{m.group(2)}?v={v}{m.group(3)}"
    return _LINK.sub(sub, html)


_pages: dict[Path, str] = {}


def page(file: Path) -> str:
    """A page's HTML with its asset links stamped, read once per process."""
    if file not in _pages:
        html = stamp_html(file.read_text())
        # The page's own version, in the page: it asks app_build() later and
        # offers "Update now" when the two differ (app.js, _checkForUpdate).
        _pages[file] = html.replace(_BUILD_SLOT, _BUILD_SLOT.replace('""', f'"{_digest(html)}"'))
    return _pages[file]


_BUILD_SLOT = '<meta name="app-build" content=""/>'


def _digest(html: str) -> str:
    return hashlib.sha256(html.encode()).hexdigest()[:10]


def app_build() -> str:
    """The version of the web app's page: its HTML and, through their stamps,
    every script and stylesheet it names. A deploy that changes only the
    server leaves it as it was, so nobody is asked to update for nothing."""
    m = re.search(r'<meta name="app-build" content="([0-9a-f]+)"/>', page(_ROOTS["/web/"] / "index.html"))
    return m.group(1) if m else ""


def is_current_stamp(path: str, query: str) -> bool:
    """True when the request names the asset by its CURRENT stamp — the only
    case that may be cached as immutable."""
    if not query.startswith("v=") or "&" in query:
        return False
    v = stamp_for(path)
    return v is not None and query[2:] == v
