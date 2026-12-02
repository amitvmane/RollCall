"""
The live release (version.json's DeployedOnProd == "Y" entry) — one reader
for every surface: /version, the web page's "What's new", and the automatic
post to every group after a deploy that brings a NEW version.

Announce rule (owner's request, 2026-12-02 — this replaces running
/broadcast by hand after each release):
  - a group hears about a release once, when the live version number goes UP;
  - a fix that amends the live entry, a restart, a reconnect or a rollback
    announces nothing — the version number didn't rise;
  - the first boot with this code (no record yet) records the live version
    WITHOUT posting, so a release already announced by hand isn't sent twice;
  - the version is recorded BEFORE posting, so a crash or restart part-way
    through never posts it to the same groups again (a missed group is
    better than a doubled post) — in the database by compare-and-set (one
    winner even if two processes boot together) AND in a marker file in
    the data folder (a restored older database can't bring it back);
  - each group gets one message: chat ids are de-duplicated, and a send is
    only retried after a 429, when Telegram did NOT post it (chat_outbox);
  - Telegram groups only: no private chats, no web-only groups (they see it
    on the web page), never a chat id the bot can't post to.
  - RELEASE_ANNOUNCE=off turns the post off (the web page still shows it).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Optional

VERSION_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "version.json")
ANNOUNCED_KEY = "release_announced_version"


class ReleaseUnavailable(Exception):
    """version.json is missing or unreadable."""


def live_release() -> Optional[dict]:
    """The newest entry flagged DeployedOnProd == "Y", or None if there is
    none. Raises ReleaseUnavailable when version.json can't be read."""
    try:
        with open(VERSION_FILE, "r") as f:
            data = json.load(f)
    except FileNotFoundError as e:
        raise ReleaseUnavailable("version.json not found") from e
    except (json.JSONDecodeError, ValueError) as e:
        raise ReleaseUnavailable("version.json is not valid JSON") from e
    for entry in reversed(data if isinstance(data, list) else []):
        if isinstance(entry, dict) and entry.get("DeployedOnProd") == "Y":
            return entry
    return None


def friendly_release_date(raw: Optional[str]) -> str:
    """"30-10-2026 14:40 IST" → "30 October 2026". Only the date part is
    parsed; anything unparseable is shown as written (not worth raising over)."""
    from datetime import datetime as _dt
    raw = (raw or "").strip()
    if not raw:
        return ""
    try:
        parsed = _dt.strptime(raw.split(" ")[0], "%d-%m-%Y")
    except ValueError:
        return raw
    return f"{parsed.day} {parsed.strftime('%B %Y')}"


def format_release(version: dict) -> str:
    """One version.json entry as members read it: the description as written
    (it carries its own "11.2 — Title" header; one is added only if missing)
    and a plain release date."""
    desc = str(version.get("Description") or "").strip()
    ver = version.get("Version")
    if ver is not None and not desc.startswith(str(ver)):
        desc = f"RollCall v{ver}" + ("\n\n" + desc if desc else "")
    released = friendly_release_date(version.get("DeployedDatetime"))
    if released:
        desc += f"\n\nReleased {released}"
    return desc


def web_payload() -> dict:
    """What the web page shows: {version, text, released} — or available False."""
    try:
        rel = live_release()
    except ReleaseUnavailable:
        rel = None
    if not rel:
        return {"available": False}
    return {"available": True, "version": str(rel.get("Version")),
            "text": format_release(rel),
            "released": friendly_release_date(rel.get("DeployedDatetime"))}


# ── automatic post after a deploy ──────────────────────────────────────────

def _num(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def enabled() -> bool:
    return os.environ.get("RELEASE_ANNOUNCE", "on").strip().lower() not in ("off", "0", "false", "no")


# Where the "already announced" version is recorded. Two records, and the
# HIGHER one wins, so either alone prevents a repeat:
#   1. system_config[ANNOUNCED_KEY] — advanced by an atomic compare-and-set,
#      so two bot processes booting at once can't both win;
#   2. a marker file in the data folder (RELEASE_MARK_FILE, default
#      /app/data/release_announced when that folder exists) — outside the
#      database, so restoring an older backup can't make the bot post a
#      release it already posted.
_DEFAULT_MARK = "/app/data/release_announced"


def _mark_path() -> Optional[str]:
    p = os.environ.get("RELEASE_MARK_FILE", "").strip()
    if p:
        return p
    return _DEFAULT_MARK if os.path.isdir(os.path.dirname(_DEFAULT_MARK)) else None


def _read_mark() -> Optional[str]:
    p = _mark_path()
    if not p:
        return None
    try:
        with open(p, "r") as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None
    except Exception:
        logging.exception("[release] marker file unreadable: %s", p)
        return None


def _write_mark(value: str) -> None:
    p = _mark_path()
    if not p:
        return
    try:
        tmp = p + ".tmp"
        with open(tmp, "w") as f:
            f.write(value)
        os.replace(tmp, p)          # atomic: never a half-written marker
    except Exception:
        logging.exception("[release] marker file not written: %s", p)


def _db_swap(old: Optional[str], new: str) -> bool:
    """Atomically move the DB record from `old` (None = no row) to `new`.
    True only if THIS call made the change."""
    import db
    ph = "%s" if db.db_type == "postgresql" else "?"
    try:
        with db._cursor(commit=True) as c:
            if old is None:
                if db.db_type == "postgresql":
                    c.execute(f"INSERT INTO system_config (key, value, updated_at) VALUES ({ph}, {ph}, CURRENT_TIMESTAMP) "
                              f"ON CONFLICT (key) DO NOTHING", (ANNOUNCED_KEY, new))
                else:
                    c.execute(f"INSERT OR IGNORE INTO system_config (key, value, updated_at) "
                              f"VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)", (ANNOUNCED_KEY, new))
            else:
                c.execute(f"UPDATE system_config SET value = {ph}, updated_at = CURRENT_TIMESTAMP "
                          f"WHERE key = {ph} AND value = {ph}", (new, ANNOUNCED_KEY, old))
            return c.rowcount == 1
    except Exception:
        logging.exception("[release] could not record the announced version")
        return False


def claim_new_release() -> Optional[dict]:
    """The live release if it should be posted now — recorded as posted
    before returning, by exactly one caller — else None. See the module
    docstring for the rule."""
    try:
        rel = live_release()
    except ReleaseUnavailable:
        logging.warning("[release] version.json unreadable — nothing announced")
        return None
    if not rel:
        return None
    ver = _num(rel.get("Version"))
    if ver is None:
        return None
    live_s = str(rel.get("Version"))
    import db
    db_raw = db.get_system_config(ANNOUNCED_KEY)
    file_raw = _read_mark()
    known = [(n, raw) for raw in (db_raw, file_raw) if (n := _num(raw)) is not None]
    if not known:
        # First run (or both records gone): record, don't post — the live
        # release was announced by hand, or there is no way to know it wasn't.
        _db_swap(db_raw, live_s)
        _write_mark(live_s)
        logging.info("[release] no record yet: recorded %s as already announced", live_s)
        return None
    last, last_raw = max(known)
    if ver <= last:
        # Nothing new. Bring a lagging record (a restored database, a lost
        # marker file) up to the higher one, so it can't drift back.
        if _num(db_raw) is None or _num(db_raw) < last:
            _db_swap(db_raw, last_raw)
        if _num(file_raw) is None or _num(file_raw) < last:
            _write_mark(last_raw)
        return None
    # Record first — by compare-and-set, so only one process wins — then post.
    if not _db_swap(db_raw, live_s):
        logging.warning("[release] %s already claimed elsewhere — not posting", live_s)
        return None
    _write_mark(live_s)
    return rel


def target_chats() -> list[int]:
    """Telegram groups: negative ids that aren't this app's web-only groups."""
    import db
    from identity_space import is_local_chat
    out: list[int] = []
    for cid in dict.fromkeys(db.get_all_chat_ids()):     # each chat once
        try:
            cid = int(cid)
        except (TypeError, ValueError):
            continue
        if cid < 0 and not is_local_chat(cid) and cid not in out:
            out.append(cid)
    return out


async def announce_new_release(bot, owners: list[int], gap_seconds: float = 0.2) -> Optional[dict]:
    """Post a newly deployed release to every Telegram group, once; DM the
    owners how it went. Returns {version, sent, failed} or None if nothing
    was due. Sends are paced (chat_outbox waits out any 429), and a group
    that refuses (bot removed, etc.) is counted and skipped."""
    if not enabled():
        return None
    rel = claim_new_release()
    if rel is None:
        return None
    text = format_release(rel)
    sent = failed = 0
    for cid in target_chats():
        try:
            await bot.send_message(cid, text)
            sent += 1
        except Exception as e:
            failed += 1
            logging.warning("[release] %s not posted to %s: %s", rel.get("Version"), cid, e)
        if gap_seconds:
            await asyncio.sleep(gap_seconds)   # well under Telegram's ~30/s bot-wide limit
    logging.info("[release] %s posted to %d group(s), %d failed", rel.get("Version"), sent, failed)
    for uid in owners:
        try:
            await bot.send_message(uid, f"📣 Release {rel.get('Version')} posted to {sent} group(s)"
                                        + (f", {failed} failed (bot removed or no rights)." if failed else "."))
        except Exception:
            logging.warning("[release] owner %s not told about the post", uid)
    return {"version": rel.get("Version"), "sent": sent, "failed": failed}
