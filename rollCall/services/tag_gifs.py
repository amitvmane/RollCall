"""
The GIFs the post-game tag post rides on — managed by the bot owner.

Two lists: ⏰ "late" (someone came late) and 👻 "noshow" (someone ghosted).
The owner adds a GIF by sending it to the bot in a private chat (stored as
Telegram's file_id — no outside link to die) or by https link, switches any
one off without losing it, or removes it. Every group's tag post picks at
random from the switched-on GIFs of the list that fits the game.

Owner = config.ADMINS (services/app_usage.can_see — the same people as
/health). Stored as one JSON value in system_config["tag_gifs"], so no
schema change: {"next_id": n, "late": [entry…], "noshow": [entry…]} with
entry = {"id", "ref", "label", "on", "by", "at"}. Until the owner changes
anything, "late" is the owner's original picks (late_arrivals.LATE_GIFS)
and "noshow" is empty (no-show-only posts stay plain text).
"""
from __future__ import annotations

import json
import logging
import random
import re
from datetime import datetime, timezone

import db

KINDS = ("late", "noshow")
KIND_LABEL = {"late": "⏰ Late", "noshow": "👻 No-show"}
MAX_PER_KIND = 25
_KEY = "tag_gifs"
_URL = re.compile(r"^https://[^\s<>\"']{4,490}$")
# A Telegram file_id: URL-safe base64-ish, tens of characters.
_FILE_ID = re.compile(r"^[A-Za-z0-9_\-]{20,250}$")


def is_owner(user_id) -> bool:
    from services import app_usage
    return app_usage.can_see(user_id)


def is_url(ref: str) -> bool:
    return (ref or "").startswith("https://")


def _defaults() -> dict:
    from services.late_arrivals import LATE_GIFS
    late = [{"id": i + 1, "ref": url, "label": "", "on": True, "by": None, "at": None}
            for i, url in enumerate(LATE_GIFS)]
    return {"next_id": len(late) + 1, "late": late, "noshow": []}


def _load() -> dict:
    raw = db.get_system_config(_KEY)
    if not raw:
        return _defaults()
    try:
        data = json.loads(raw)
        for k in KINDS:
            data.setdefault(k, [])
        data.setdefault("next_id", 1 + max([e["id"] for k in KINDS for e in data[k]] or [0]))
        return data
    except Exception:
        logging.exception("tag_gifs: stored value unreadable — using the defaults")
        return _defaults()


def _save(data: dict) -> None:
    db.set_system_config(_KEY, json.dumps(data, ensure_ascii=False))


def kind_of(kind: str) -> str:
    """'late' or 'noshow' (also accepts ghost / missing / no-show)."""
    from exceptions import incorrectParameter
    k = (kind or "").strip().lower().replace("-", "").replace("_", "")
    k = {"ghost": "noshow", "ghosts": "noshow", "noshows": "noshow", "missing": "noshow"}.get(k, k)
    if k not in KINDS:
        raise incorrectParameter("Which list? late or noshow.")
    return k


def listing() -> dict:
    """{late: [entry…], noshow: [entry…]} — every GIF, on or off."""
    data = _load()
    return {k: list(data[k]) for k in KINDS}


def check_ref(ref: str) -> str:
    """The ref as it will be stored, or raise: an https link to the GIF, or a
    Telegram file_id (what the bot gets when you send it a GIF)."""
    from exceptions import incorrectParameter
    ref = (ref or "").strip()
    if _URL.match(ref) or _FILE_ID.match(ref):
        return ref
    if ref.startswith("http://"):
        raise incorrectParameter("Use an https:// link to the GIF.")
    raise incorrectParameter("That isn't a GIF link. Send the GIF to the bot in a private chat, "
                             "or give an https:// link to a .gif (GIPHY: right-click → Copy image address).")


def add(kind: str, ref: str, label: str, owner_id: int) -> dict:
    """Add a GIF (on). A GIF already in that list is not added twice."""
    from exceptions import incorrectParameter
    k = kind_of(kind)
    ref = check_ref(ref)
    label = (label or "").strip()[:60]
    data = _load()
    for e in data[k]:
        if e["ref"] == ref:
            raise incorrectParameter(f"That GIF is already in the {KIND_LABEL[k]} list (#{e['id']}).")
    if len(data[k]) >= MAX_PER_KIND:
        raise incorrectParameter(f"The {KIND_LABEL[k]} list is full ({MAX_PER_KIND}) — remove one first.")
    entry = {"id": data["next_id"], "ref": ref, "label": label, "on": True, "by": owner_id,
             "at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")}
    data["next_id"] += 1
    data[k].append(entry)
    _save(data)
    return {"kind": k, **entry}


def _find(data: dict, gif_id: int):
    for k in KINDS:
        for e in data[k]:
            if e["id"] == gif_id:
                return k, e
    from exceptions import incorrectParameter
    raise incorrectParameter("That GIF isn't in the lists any more.")


def get(gif_id: int) -> dict:
    k, e = _find(_load(), int(gif_id))
    return {"kind": k, **e}


def set_on(gif_id: int, on: bool) -> dict:
    data = _load()
    k, e = _find(data, int(gif_id))
    e["on"] = bool(on)
    _save(data)
    return {"kind": k, **e}


def remove(gif_id: int) -> dict:
    data = _load()
    k, e = _find(data, int(gif_id))
    data[k] = [x for x in data[k] if x["id"] != e["id"]]
    _save(data)
    return {"kind": k, **e}


def pick(kind: str) -> str | None:
    """A random switched-on GIF from that list, or None (then: text)."""
    on = [e["ref"] for e in _load().get(kind, []) if e.get("on")]
    return random.choice(on) if on else None


def name(e: dict) -> str:
    """How a GIF is listed: its label, else where it came from."""
    if e.get("label"):
        return e["label"]
    if is_url(e["ref"]):
        host = re.sub(r"^https://(www\.|media\d*\.)?", "", e["ref"]).split("/")[0]
        return f"GIF #{e['id']} ({host})"
    return f"GIF #{e['id']} (sent in Telegram)"


def preview_failed_reason(exc: Exception) -> str:
    """Why Telegram wouldn't show a GIF to the owner: they never opened a chat
    with the bot (it may not message first), or the link isn't a usable GIF."""
    t = str(exc).lower()
    if any(w in t for w in ("chat not found", "bot was blocked", "forbidden", "can't initiate")):
        return ("I can't message you in Telegram yet — open a chat with the bot and send /start, "
                "then try again. Nothing was added.")
    return ("Telegram couldn't use that link as a GIF — nothing was added. "
            "Use the GIF's direct .gif address, or send the GIF to the bot.")
