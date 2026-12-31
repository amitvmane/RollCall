"""The dues record: a copy of a group's whole dues ledger that outlives the
bot and its database (owner, 2026-12-30: "even if whole DB gets corrupted or
rollcall bot dies").

One CSV file per group with every balance, every ledger and fund entry and
every game. It reads in any spreadsheet without the bot, and
scripts/restore_dues_record.py puts it back into an empty or older database.
Where it is kept, each independent of the others:

  * the group's own chat, Sunday evening: on the weekly dues reminder, one
    message (owner, 2026-12-31), or alone and silent when no reminder goes out.
    Not touched between Sundays; payments are in the chat as they happen.
  * the backup folder (BACKUP_DIR/dues), a few minutes after money moves; the
    off-site copy ships it too.
  * by email, Sunday evening, to the admins who asked for it.

A database that lost entries never overwrites a good record: with fewer
entries than the last record had, a NEW file is started, and the next post says so. What the
last record held is therefore also kept outside the database (<chat>.json).
"""
import csv
import io
import json
import logging
import os
import re
import time
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

import db
import money as _money
from exceptions import incorrectParameter
from utils.text import _CSV_FORMULA_START, csv_cell

QUIET_SECONDS = 5 * 60          # after the last change, so a settle is one update
MAX_WAIT_SECONDS = 30 * 60      # but never later than this
RETRY_SECONDS = 60 * 60
KEEP_FILES = 8                  # weekly files a group keeps in the backup folder
MAIL_TAG = "dues_record"
VERSION = 1
COLUMNS = ("section", "date", "name", "user_id", "game", "what", "amount", "currency", "note", "by", "by_id", "data")
_waiting: dict = {}             # chat -> [entries, first seen, last changed]
_post_after: dict = {}          # chat -> no Sunday post before this (one try an hour)


# ── The file ─────────────────────────────────────────────────────────────────

def _all_entries(chat_id: int) -> tuple[list, list]:
    """(dues, fund), oldest first. Read without the readers' catch-all: a
    record must fail, not come out empty."""
    return db.get_all_money_rows(chat_id)


def build(chat_id: int) -> str:
    """The whole record as CSV text."""
    from services import dues as dues_svc
    dues, fund = _all_entries(chat_id)
    code, num = _money.currency_of(chat_id), lambda n: _money.as_number(chat_id, n)
    games = db.get_games_for_record(chat_id)
    titles = {g["id"]: dues_svc.game_name(chat_id, g["title"], g["id"]) for g in games}
    chat = db.get_or_create_chat(chat_id)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(COLUMNS)

    def row(section, date="", name="", uid="", game="", what="", amount="", note="", by="", by_id="", data=""):
        w.writerow([csv_cell(v) for v in (
            section, date or "", name or "", uid if uid is not None else "", game or "", what or "", amount,
            code if amount != "" else "", note or "", by or "", by_id if by_id is not None else "",
            json.dumps(data, ensure_ascii=False) if data else "")])
    row("about", _now(), chat.get("group_name") or "", what="dues record",
        note="Everything RollCall knows about this group's dues. Plus = owes, minus = paid or in credit.",
        data={"version": VERSION, "chat_id": chat_id, "currency": code, "dues": len(dues), "fund": len(fund)})
    for b in sorted(db.get_all_dues_balances(chat_id, nonzero_only=False), key=lambda b: -b["balance"]):
        row("balance", name=b.get("label") or b["member_name"], uid=b["user_id"], amount=num(b["balance"]),
            what="owes" if b["balance"] > 0 else "in credit" if b["balance"] < 0 else "settled")
    row("balance", name="Group fund", what="fund", amount=num(sum(t["amount"] for t in fund)))
    for what, value in (("game money goes to", chat.get("upi_vpa")), ("fines go to", chat.get("treasury_upi"))):
        if value:
            row("setting", what=what, note=value)
    for t in db.get_penalty_tiers(chat_id):
        row("setting", name=t["name"], what="penalty", amount=num(t["amount"]), note=t.get("description"))
    for e in dues:
        label = dues_svc.name_of(chat_id, e)
        row("entry", e["created_at"], label, e["user_id"], titles.get(e["rollcall_id"]), e["entry_type"],
            num(e["amount"]), dues_svc.memo_text(e, chat_id), e["created_by_name"], e["created_by_uid"],
            _short(memo=e["memo"] if (e["memo"] or "").startswith(dues_svc._PAY_TO) else None, name=e["member_name"] if e["member_name"] != label else None, game=e["rollcall_id"]))
    for t in fund:
        row("fund", t["created_at"], game=titles.get(t["rollcall_id"]), what=t["txn_type"], amount=num(t["amount"]),
            note=t["description"], by=t["created_by_name"], by_id=t["created_by_uid"],
            data=_short(game=t["rollcall_id"]))
    for g in games:
        c = g["closure"]
        row("game", (c or {}).get("created_at") or g["created_at"], (c or {}).get("collector_name"),
            (c or {}).get("collector_uid"), titles[g["id"]], "settled" if c else "not settled",
            num(c["ground_cost"]) if c else "", f"{c['in_count']} players, {num(c['per_head'])} each" if c else "",
            (c or {}).get("closed_by_name"), (c or {}).get("closed_by_uid"),
            _short(game=g["id"], title=g["title"], opened=str(g["created_at"] or ""),
                   closure={k: str(num(c[k])) if k in db.CLOSURE_MONEY else c[k] for k in _CLOSURE} if c else None))
    return out.getvalue()


_CLOSURE = ("title", "ground_cost", "in_count", "subsidy", "per_head", "rounding_step", "remainder", "collector_uid",
            "collector_name", "collector_paid_ground", "collector_upi", "group_upi", "closed_by_uid",
            "closed_by_name", "created_at")


def _short(**kw) -> dict:
    return {k: v for k, v in kw.items() if v is not None}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── Putting it back ──────────────────────────────────────────────────────────

def parse(text: str) -> dict:
    """{about, entries, fund, games, balances} of a record file. Refuses a
    file that isn't one, or was cut short."""
    def plain(v):
        return v[1:] if v[:1] == "'" and v[1:2] in _CSV_FORMULA_START and v[1:] else v
    try:
        rows = [{k: plain(v or "") for k, v in r.items()} for r in csv.DictReader(io.StringIO(text.lstrip("\ufeff")))]
        for r in rows:
            r["data"] = json.loads(r["data"]) if r["data"] else {}
        about = next(r for r in rows if r["section"] == "about")["data"]
        entries, fund = ([r for r in rows if r["section"] == s] for s in ("entry", "fund"))
        for r in rows:
            r["amount"] = Decimal(r["amount"]) if r["amount"] else None
    except (KeyError, StopIteration, ValueError, AttributeError, InvalidOperation):
        raise incorrectParameter("This isn't a dues record file, or it was changed in a spreadsheet program.")
    if len(entries) != about["dues"] or len(fund) != about["fund"]:
        raise incorrectParameter(f"The file is incomplete: it should have {about['dues']} dues and {about['fund']} "
                                 f"fund entries, and has {len(entries)} and {len(fund)}.")
    return {"about": about, "entries": entries, "fund": fund,
            "games": [r for r in rows if r["section"] == "game"],
            "balances": [r for r in rows if r["section"] == "balance"]}


def restore(chat_id: int, text: str, apply: bool = False) -> dict:
    """Add to this database whatever the record has and it doesn't: all of it
    in a new database, the last days in one restored from an older backup.
    Nothing is changed or removed, and running it twice adds nothing.

    An entry is tied to its game only when that very game is here (id, title
    and when it was opened): a new database gives old numbers to new games.
    Returns {dues, fund, games, unlinked, extra, wrong, applied}; `wrong`: the
    balances that would not come out as the record says."""
    rec = parse(text)
    if rec["about"]["chat_id"] != chat_id:
        raise incorrectParameter("This record belongs to another group.")
    have_dues, have_fund = _all_entries(chat_id)
    code = rec["about"]["currency"]
    if code != _money.currency_of(chat_id):
        if have_dues or have_fund:
            raise incorrectParameter(f"The record is in {code}, this group's money here isn't.")
        if not apply:
            raise incorrectParameter(f"Set the group's currency first: /currency {code}")
        from services import dues as dues_svc
        dues_svc.set_currency(chat_id, code, 0, "Restore")
    unit = Decimal(10) ** _money.decimals(chat_id)

    def stored(v) -> int:
        n = Decimal(str(v)) * unit
        if n != n.to_integral_value():
            raise incorrectParameter("An amount in the record has more decimals than this group counts in.")
        return int(n)
    here = {g["id"]: g for g in db.get_games_for_record(chat_id, every=True)}
    same = {g["data"]["game"] for g in rec["games"] if g["data"]["game"] in here
            and (here[g["data"]["game"]]["title"] or None) == g["data"].get("title")
            and str(here[g["data"]["game"]]["created_at"] or "") == g["data"].get("opened", "")}

    def uid(v):
        return int(v) if v != "" else None

    def missing(rows, have, make, key) -> list:
        """Rows of the record that aren't here, counted: two alike are two."""
        left, out = Counter(key(h) for h in have), []
        for r in rows:
            m = make(r)
            if left[key(m)] > 0:
                left[key(m)] -= 1
            else:
                out.append(m)
        return out
    dues = missing(rec["entries"], have_dues, lambda r: {
        "rollcall_id": r["data"].get("game"), "user_id": uid(r["user_id"]), "member_name": r["data"].get("name", r["name"]),
        "entry_type": r["what"], "amount": stored(r["amount"]), "memo": r["data"].get("memo", r["note"]), "created_by_uid": uid(r["by_id"]) or 0,
        "created_by_name": r["by"], "created_at": r["date"]},
        lambda e: (e["created_at"], e["user_id"], e["member_name"], e["entry_type"], e["amount"], e["memo"] or ""))
    fund = missing(rec["fund"], have_fund, lambda r: {
        "rollcall_id": r["data"].get("game"), "txn_type": r["what"], "amount": stored(r["amount"]),
        "description": r["note"], "created_by_uid": uid(r["by_id"]) or 0, "created_by_name": r["by"],
        "created_at": r["date"]},
        lambda t: (t["created_at"], t["txn_type"], t["amount"], t["description"] or ""))
    unlinked = 0
    for r in dues + fund:
        if r["rollcall_id"] is not None and r["rollcall_id"] not in same:
            r["rollcall_id"] = None
            unlinked += 1
    closures = []
    for g in rec["games"]:
        c, gid = g["data"].get("closure"), g["data"]["game"]
        if c and gid in same and here[gid]["closure"] is None:
            closures.append({**c, "rollcall_id": gid, **{k: stored(c[k]) for k in db.CLOSURE_MONEY if k in c}})
    result = {"dues": len(dues), "fund": len(fund), "games": len(closures), "unlinked": unlinked,
              "extra": max(0, len(have_dues) + len(dues) - len(rec["entries"])), "applied": False}
    want = {(r["user_id"] or r["name"].lower()): stored(r["amount"]) for r in rec["balances"] if r["what"] != "fund"}
    try:
        with db.transaction():
            db.restore_money_rows(chat_id, dues, fund, closures)
            # The same sum the file was made with; names merged since then
            # (or not yet, in a new database) can differ: shown, not hidden.
            now = {(str(b["user_id"]) if b["user_id"] is not None else (b.get("label") or b["member_name"]).lower()):
                   b["balance"] for b in db.get_all_dues_balances(chat_id, nonzero_only=False)}
            result["wrong"] = [] if result["extra"] else sorted(
                str(k) for k in want.keys() | now.keys() if want.get(k, 0) != now.get(k, 0))
            if not apply:
                raise _Preview
        result["applied"] = True
    except _Preview:
        pass
    return result


class _Preview(Exception):
    """Rolls a dry run back."""


# ── Settings (no schema: system_config) ──────────────────────────────────────

def is_on(chat_id: int) -> bool:
    return db.get_system_config(f"dues_record_off:{chat_id}") != "1"


def set_on(chat_id: int, on: bool, actor_uid: int, actor_name: str) -> None:
    db.set_system_config(f"dues_record_off:{chat_id}", "" if on else "1")
    db.log_admin_action(chat_id, actor_uid, actor_name, "dues_record", details="on" if on else "off")


def _mailed_to(chat_id: int) -> list:
    try:
        return [int(u) for u in json.loads(db.get_system_config(f"dues_record_mail:{chat_id}") or "[]")]
    except ValueError:
        return []


def _address(user_id: int) -> Optional[tuple]:
    """(principal id, email) of someone who linked an address, else None."""
    from services import principals
    pid = principals.principal_for_user(user_id)
    email = principals.binding_for(pid, principals.EMAIL) if pid else None
    return (pid, email) if email else None


def mail_state(chat_id: int, user_id: int) -> Optional[bool]:
    """Does this admin get it by email? None: they can't (no email here, or
    none linked)."""
    from services import email_auth
    if not email_auth.enabled() or not _address(user_id):
        return None
    return user_id in _mailed_to(chat_id)


def set_mail(chat_id: int, user_id: int, on: bool) -> None:
    """On or off for this admin alone; only ever their own linked address."""
    if on and mail_state(chat_id, user_id) is None:
        raise incorrectParameter("Link your email to your account first: web page → Account.")
    if on:
        from services import email_notify
        if email_notify.get_pref(_address(user_id)[0]) == email_notify.OFF:
            raise incorrectParameter("You switched RollCall's emails off: turn them on in Account first.")
    left = [u for u in _mailed_to(chat_id) if u != user_id]
    db.set_system_config(f"dues_record_mail:{chat_id}", json.dumps(left + [user_id] if on else left))


# ── Where the last record is, kept outside the database too ──────────────────

def folder() -> Optional[str]:
    """BACKUP_DIR/dues, or None where there is no backup folder (tests)."""
    base = os.environ.get("BACKUP_DIR", "").strip() or "/app/data/backups"
    if not os.path.isdir(base) and not os.path.isdir(os.path.dirname(base)):
        return None
    path = os.path.join(base, "dues")
    try:
        os.makedirs(path, exist_ok=True)
        return path
    except OSError:
        logging.warning("[dues_record] can't use %s", path, exc_info=True)
        return None


def _write(name: str, text: str) -> None:
    path = folder()
    if not path:
        return
    tmp = os.path.join(path, name + ".part")
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.replace(tmp, os.path.join(path, name))
    except OSError:
        logging.warning("[dues_record] can't write %s", name, exc_info=True)


def _state(chat_id: int) -> dict:
    """What the last record held and where it was posted: the one with most
    entries of the database's and the folder's, so an older database put back
    can't forget it."""
    found = [db.get_system_config(f"dues_record:{chat_id}")]
    path = folder()
    if path:
        try:
            with open(os.path.join(path, f"{chat_id}.json"), encoding="utf-8") as f:
                found.append(f.read())
        except OSError:
            pass
    states = []
    for raw in found:
        try:
            states.append(json.loads(raw))
        except (TypeError, ValueError):
            pass
    return max(states, key=lambda s: sum(s.get("entries", [0, 0])), default={})


def _keep(chat_id: int, state: dict) -> None:
    db.set_system_config(f"dues_record:{chat_id}", json.dumps(state))
    _write(f"{chat_id}.json", json.dumps(state))


def _prune(chat_id: int) -> None:
    path = folder()
    if path:
        mine = sorted(n for n in os.listdir(path) if n.startswith(f"dues-record{chat_id}-") and n.endswith(".csv"))
        for n in mine[:-KEEP_FILES]:
            try:
                os.remove(os.path.join(path, n))
            except OSError:
                pass


# ── Posting it ───────────────────────────────────────────────────────────────

CAPTION_MAX = 1024              # Telegram's limit for the text on a file, in letters as shown
_TAG = re.compile(r"\[((?:\\.|[^\]])*)\]\(tg://user\?id=-?\d+\)")


def fits(text: str) -> bool:
    """Short enough to stand on a file (Telegram counts UTF-16 units, without
    the formatting; the formatting is counted here too, bar the tags)."""
    return len(_TAG.sub(r"\1", text).encode("utf-16-le")) // 2 <= CAPTION_MAX


def summary(chat_id: int) -> str:
    """"4 people owe ₹500": the reminder's own words, so the two always agree."""
    from services import dues as dues_svc
    return dues_svc.remind_dues(chat_id)["announcement"].split("\n", 1)[0].split(" — ", 1)[-1]


def footnote(chat_id: int) -> str:
    """Under any message carrying the file: what it is and of when. The text
    above it may follow later payments, the file doesn't."""
    from services.templates import _chat_tz
    now = datetime.now(_chat_tz(chat_id))
    return ("\n\n" + ("⚠️ This file has fewer entries than the one before it. Keep the older file too.\n"
                      if _state(chat_id).get("warn") else "")
            + f"📎 The file has every balance and entry as of {now.day} {now:%b %Y, %H:%M}.")


def caption(chat_id: int) -> str:
    """The text of a record posted without a reminder: the same list, nobody tagged."""
    from services import dues as dues_svc
    text = _TAG.sub(r"\1", dues_svc.remind_dues(chat_id)["announcement"]).replace(
        "🔔 *Dues reminder*", "📒 *Dues record*", 1)
    if not text.startswith("📒"):
        text = f"📒 *Dues record* — {text}"
    foot = footnote(chat_id)
    return (text if fits(text + foot) else text.split("\n", 1)[0]) + foot


def save(chat_id: int) -> str:
    """Bring the copy in the backup folder up to date; returns the file's text.
    Fewer entries than the last record had: a new file, never over the old
    one, and the next one posted says so."""
    from services.templates import _chat_tz
    text, now = build(chat_id), datetime.now(_chat_tz(chat_id))
    entries = list(db.money_counts().get(chat_id, (0, 0)))
    state, week = _state(chat_id), now.strftime("%G-W%V")
    before = state.get("entries", [0, 0])
    shrunk = entries[0] < before[0] or entries[1] < before[1]
    if shrunk:
        logging.error("[dues_record] chat %s has fewer money entries than its last record (%s, was %s): "
                      "a new file is started, the old one is left", chat_id, entries, before)
    part = 0 if state.get("week") != week else state.get("part", 0) + (1 if shrunk else 0)
    _write(f"dues-record{chat_id}-{week}{f'-{part}' if part else ''}.csv", text)
    _prune(chat_id)
    _keep(chat_id, {**{k: v for k, v in state.items() if k != "mid"}, "week": week, "part": part,
                    "entries": entries, "warn": bool(shrunk or state.get("warn"))})
    return text


async def post(chat_id: int, words: Optional[str] = None, sunday: bool = False, **kwargs):
    """Send the file to the chat, with words (Markdown; None: its own list)
    on it. Returns the message sent. sunday: this was the week's file."""
    from telebot.types import InputFile
    from bot_state import bot
    from services.templates import _chat_tz
    text, now = save(chat_id), datetime.now(_chat_tz(chat_id))
    words = caption(chat_id) if words is None else words
    name = f"dues-record-{now:%Y-%m-%d}.csv"

    def send(**how):
        # The mark in front: Excel reads names right.
        return bot.send_document(chat_id, InputFile(io.BytesIO(text.encode("utf-8-sig")), file_name=name),
                                 caption=words, visible_file_name=name, **how, **kwargs)
    try:
        sent = await send(parse_mode="Markdown")
    except Exception as e:
        if "can't parse entities" not in str(e).lower():
            raise
        words = _TAG.sub(r"\1", words)
        sent = await send()
    state = _state(chat_id)
    _keep(chat_id, {**state, "warn": False, "posted": state["entries"],
                    **({"sunday": now.strftime("%G-W%V")} if sunday else {})})
    return sent


async def post_weekly() -> None:
    """Sunday from 18:00, after the reminders: groups whose reminder didn't
    carry the file (nobody owes, reminders off, or one went out just before)
    get it alone and silently, if money moved since the last one."""
    from identity_space import is_local_chat
    from services.templates import _chat_tz
    counts = None
    for chat_id in db.get_dues_chat_ids():
        now = datetime.now(_chat_tz(chat_id))
        if (now.weekday() != 6 or now.hour < 18 or is_local_chat(chat_id) or not is_on(chat_id)
                or time.monotonic() < _post_after.get(chat_id, 0)):
            continue
        counts = db.money_counts() if counts is None else counts
        entries, state = list(counts.get(chat_id, (0, 0))), _state(chat_id)
        if not any(entries) or state.get("sunday") == now.strftime("%G-W%V") or state.get("posted") == entries:
            continue
        _post_after[chat_id] = time.monotonic() + RETRY_SECONDS
        try:
            await post(chat_id, sunday=True, disable_notification=True)
        except Exception as e:
            if any(s in str(e).lower() for s in ("chat not found", "kicked", "not a member", "deactivated")):
                logging.info("[dues_record] chat %s: the bot isn't there any more", chat_id)
            else:
                logging.exception("[dues_record] chat %s: not posted, trying again in an hour", chat_id)


async def tick() -> None:
    """Every minute: update the backup folder's copy for groups whose money
    moved and has been quiet for a few minutes. Nothing is posted."""
    on, clock = set(db.get_dues_chat_ids()), time.monotonic()
    for chat_id, entries in db.money_counts().items():
        if chat_id not in on:
            _waiting.pop(chat_id, None)
            continue
        held = _waiting.get(chat_id)
        if held is None:
            if list(entries) == _state(chat_id).get("entries"):
                _waiting[chat_id] = [entries, None, None]       # up to date: no file read next minute
            else:
                _waiting[chat_id] = [entries, clock, clock]
            continue
        if held[0] != entries:
            _waiting[chat_id] = [entries, held[1] or clock, clock]
            continue
        if held[1] is None or (clock - held[2] < QUIET_SECONDS and clock - held[1] < MAX_WAIT_SECONDS):
            continue
        try:
            save(chat_id)
            _waiting[chat_id] = [entries, None, None]
        except Exception:
            logging.exception("[dues_record] chat %s: not updated, trying again in an hour", chat_id)
            _waiting[chat_id] = [entries, clock + RETRY_SECONDS, clock + RETRY_SECONDS]


async def mail_weekly() -> None:
    """Sunday from 20:00: queue it for each admin who asked, if money moved
    since the last one. Whoever is no longer an admin doesn't get it."""
    from api.web_admin import check_web_admin_live
    from services import email_auth, email_notify
    from services.templates import _chat_tz
    if not email_auth.enabled():
        return
    on, counts = set(db.get_dues_chat_ids()), None
    for key, raw in db.get_system_configs("dues_record_mail:").items():
        chat_id = int(key.split(":", 1)[1])
        now = datetime.now(_chat_tz(chat_id))
        if raw in ("", "[]") or chat_id not in on or now.weekday() != 6 or now.hour < 20:
            continue
        counts = db.money_counts() if counts is None else counts
        stamp, last = f"dues_record_mailed:{chat_id}", list(counts.get(chat_id, (0, 0)))
        done = json.loads(db.get_system_config(stamp) or "{}")
        week = now.strftime("%G-W%V")
        if done.get("week") == week or done.get("entries") == last:
            continue
        db.set_system_config(stamp, json.dumps({"week": week, "entries": last}))
        group = db.get_or_create_chat(chat_id).get("group_name") or "your group"
        for user_id in _mailed_to(chat_id):
            to = _address(user_id)
            if to and await check_web_admin_live(chat_id, user_id):
                email_notify.queue_raw(
                    to[0], to[1], f"Dues record: {group}, {now.day} {now:%b %Y}",
                    email_notify._compose(to[0], f"The dues record of {group} is attached.",
                                          f"{summary(chat_id)}\n\nEvery balance and entry is in this file. If the bot "
                                          "or its data is ever lost, the dues can be rebuilt from it. Keep this email.",
                                          None, False), MAIL_TAG, chat_id)


def attachment(chat_id: int) -> tuple:
    """(file name, bytes) for the mail being sent."""
    return f"dues-record-{datetime.now(timezone.utc):%Y-%m-%d}.csv", build(chat_id).encode("utf-8-sig")
