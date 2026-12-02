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
    better than a doubled post);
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


def claim_new_release() -> Optional[dict]:
    """The live release if it should be posted now, recording it as posted;
    else None. See the module docstring for the rule."""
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
    import db
    last_raw = db.get_system_config(ANNOUNCED_KEY)
    last = _num(last_raw)
    if last_raw is None or last is None:
        db.set_system_config(ANNOUNCED_KEY, str(rel.get("Version")))
        logging.info("[release] first run: recorded %s as already announced", rel.get("Version"))
        return None
    if ver <= last:
        return None
    # Record first: a restart mid-post must not post it again.
    db.set_system_config(ANNOUNCED_KEY, str(rel.get("Version")))
    if db.get_system_config(ANNOUNCED_KEY) != str(rel.get("Version")):
        logging.error("[release] could not record %s — not announcing (would repeat)", rel.get("Version"))
        return None
    return rel


def target_chats() -> list[int]:
    """Telegram groups: negative ids that aren't this app's web-only groups."""
    import db
    from identity_space import is_local_chat
    out = []
    for cid in db.get_all_chat_ids():
        try:
            cid = int(cid)
        except (TypeError, ValueError):
            continue
        if cid < 0 and not is_local_chat(cid):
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
