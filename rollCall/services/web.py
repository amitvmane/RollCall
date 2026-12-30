"""
Web voting service — magic-link rollcall access for non-Telegram users.

Two access modes:
  Per-rollcall token  /web/join/{web_token}   — single rollcall, expires with rollcall
  Group token         /web/group/{group_token} — permanent, always shows active rollcalls

Framework-agnostic.
"""
import hashlib
import logging
from typing import Optional

import db
from exceptions import incorrectParameter, parameterMissing
from rollcall_manager import manager
from services import proxy as proxy_svc
from services import templates as _tmpl_svc
from services.templates import list_templates as _list_templates


def hash_login_token(token: str) -> str:
    """SHA-256 hex of a /mytoken login code — the only form ever stored.
    Shared by the bot handler that issues codes and the API route that
    redeems them."""
    return hashlib.sha256(token.encode()).hexdigest()


def _ensure_web_token(rc) -> str:
    """Return the rollcall's web_token, generating and persisting one if missing."""
    import uuid
    token = getattr(rc, "web_token", None)
    if not token:
        token = uuid.uuid4().hex
        db.update_rollcall(rc.id, web_token=token)
        rc.web_token = token
    return token


def _weather_line(rc):
    """The last forecast fetched for this rollcall (alert job or /weather).
    Never fetches: a page load must not trigger outbound calls."""
    if getattr(rc, "id", None) is None:
        return None
    try:
        from services.weather import last_for
        return last_for(rc.id)
    except Exception:
        return None


def with_lineup(rc, v: dict) -> dict:
    """The teams view plus its lineup (services.lineup), for the web page."""
    try:
        from services import lineup
        lv = lineup.view(rc, v)
        if lv["available"]:
            lv["text"] = lineup.render_text(rc, lv)   # Copy text: heading + details built in
        out = {**v, "lineup": lv}
    except Exception:
        logging.exception("lineup view failed for rollcall %s", getattr(rc, "id", None))
        out = dict(v)
    try:
        # Its own try: a bad saved version must not take the pitch view with it.
        from services import teams as teams_svc
        out["versions"] = teams_svc.versions(rc, v) if v.get("versions_saved") else []
        out["changes_log"] = teams_svc.recent_changes(rc) if v.get("versions_saved") else []
    except Exception:
        logging.exception("team versions failed for rollcall %s", getattr(rc, "id", None))
        out["versions"] = []
    return out


def _teams(rc):
    """The rollcall's team sheet (services.teams.view — read-only), or None
    while teams are off for the group (the page then shows no Teams card)."""
    if getattr(rc, "id", None) is None:
        return None
    try:
        from services.teams import enabled, view
        if not enabled(rc.chat_id):
            return None
        return with_lineup(rc, view(rc))
    except Exception:
        logging.exception("teams view failed for rollcall %s", getattr(rc, "id", None))
        return None


def _serialize_web_rollcall(rc) -> dict:
    """Minimal dict for the web voting UI."""
    finalize_str = None
    finalize_epoch = None
    if rc.finalizeDate:
        try:
            import pytz
            tz = pytz.timezone(rc.timezone or "Asia/Kolkata")
            fd = rc.finalizeDate
            # A naive value is the group's local time — Postgres' TIMESTAMP
            # column drops the offset it was saved with. Reading it as UTC
            # here (as this used to) showed the game 5h30m off on Postgres;
            # the scheduler, reminders and /calendar all read it as local.
            if fd.tzinfo is None:
                fd = tz.localize(fd)
            fd = fd.astimezone(tz)
            finalize_str = fd.strftime("%A, %d %b at %H:%M")
            finalize_epoch = fd.timestamp()
        except Exception:
            finalize_str = str(rc.finalizeDate)

    def _user_dict(u):
        uid = getattr(u, "user_id", None)
        is_proxy = not (isinstance(uid, int) and uid > 0)
        return {"name": u.name, "comment": u.comment or "", "is_proxy": is_proxy,
                "user_id": None if is_proxy else uid}

    return {
        "rollcall_id": rc.id,
        "web_token": _ensure_web_token(rc),
        "title": rc.title,
        "finalize_date": finalize_str,
        "finalize_epoch": finalize_epoch,
        "limit": rc.inListLimit,
        "location": rc.location,
        "fee": rc.event_fee,
        "fee_per_head": rc.per_head_fee(),
        "weather": _weather_line(rc),
        "teams": _teams(rc),
        "in": [_user_dict(u) for u in rc.inList],
        "out": [_user_dict(u) for u in rc.outList],
        "maybe": [_user_dict(u) for u in rc.maybeList],
        "waiting": [_user_dict(u) for u in rc.waitList],
    }


def lists_rev(chat_id: int) -> str:
    """A short fingerprint of what the group's lists show: which rollcalls
    are open, their title, time, place, fee and limit, and who is IN / OUT /
    MAYBE / waiting, in order, with notes. The web page compares it on its
    20-second poll and reloads when it changes — a vote cast in Telegram
    reached an open page only when it was reloaded or switched back to.
    In memory only (the manager's cached rollcalls): no database work."""
    parts = []
    for rc in manager.get_rollcalls(chat_id) or []:
        parts.append((rc.id, rc.title, str(rc.finalizeDate), rc.location, rc.event_fee, rc.inListLimit,
                      [[(str(u.user_id), u.name, u.comment or "") for u in lst]
                       for lst in (rc.inList, rc.outList, rc.maybeList, rc.waitList)]))
    return hashlib.sha256(repr(parts).encode()).hexdigest()[:16]


def _resolve_rc(token: str):
    """Return (chat_id, rc_index, rc) for a valid active token, or raise."""
    if not token:
        raise parameterMissing("Token is required")
    row = db.get_rollcall_by_web_token(token)
    if not row:
        raise incorrectParameter("This link is invalid or has expired.")
    chat_id = row["chat_id"]
    rc_id = row["id"]
    rollcalls = manager.get_rollcalls(chat_id)
    for idx, rc in enumerate(rollcalls):
        if rc.id == rc_id:
            return chat_id, idx, rc
    raise incorrectParameter("This rollcall has ended.")


def get_rollcall_by_token(token: str) -> dict:
    """Return rollcall info for the web voting page."""
    _, _, rc = _resolve_rc(token)
    return _serialize_web_rollcall(rc)


def locate_rollcall(token: str):
    """Return (chat_id, rc_number_1based) for a per-rollcall token, or None.

    Lets the Telegram-aware route layer mirror a web action back to the group
    chat without this framework-agnostic service touching the bot directly.
    """
    try:
        chat_id, idx, _ = _resolve_rc(token)
        return chat_id, idx + 1
    except Exception:
        return None


def _drop_own_web_guest_entry(rc, chat_id: int, tg_user_id: int, canonical_name: str):
    """Remove the guest entry a member left before verifying, if there is one.

    Someone who first votes on the web page as a guest ("Priya") and later
    verifies with Telegram would otherwise appear twice. Only an entry that is
    unmistakably that leftover is removed:

      * it is a proxy whose name equals the member's Telegram name — never the
        raw name typed into the form, which is attacker-controlled once an
        identity is verified and would let anyone delete any guest; and
      * it was self-entered on the web (proxy owner 0). A guest an admin added
        with /sif or the web proxy form belongs to that admin, is very likely
        a DIFFERENT person who shares a first name, and is left alone.

    Removed by exact id, so the guest's ghost history is untouched (the
    name-based delete wipes ghost_records chat-wide — a vote must never do
    that). Audited. Returns {"name", "status"} or None. Caller holds the lock.
    """
    wanted = (canonical_name or "").strip().lower()
    if not wanted:
        return None
    for lst, status in ((rc.inList, "in"), (rc.outList, "out"),
                        (rc.maybeList, "maybe"), (rc.waitList, "waitlist")):
        for u in list(lst):
            if not isinstance(u.user_id, str) or u.name.lower() != wanted:
                continue
            if rc.get_proxy_owner(u.user_id) != 0:
                continue
            if not db.delete_user_by_id(rc.id, u.user_id):
                return None
            rc._load_users_from_db()
            try:
                db.log_admin_action(
                    chat_id, tg_user_id, canonical_name, "web_guest_replaced",
                    target_name=u.name, rollcall_id=rc.id, details=rc.title,
                )
            except Exception:
                logging.warning("web_guest_replaced audit failed", exc_info=True)
            return {"name": u.name, "status": status}
    return None


async def vote_by_token(
    token: str,
    name: str,
    vote_type: str,
    tg_user_id: Optional[int] = None,
    comment: Optional[str] = None,
    username: Optional[str] = None,
) -> dict:
    """
    Submit a vote via magic link.

    name        — display name
    vote_type   — 'in' | 'out' | 'maybe'
    tg_user_id  — real Telegram user_id when voting from inside TG WebApp;
                  None means proxy (name-only) entry
    comment     — optional note attached to the vote

    Returns updated rollcall dict.
    Raises parameterMissing / incorrectParameter on bad input.
    """
    if not name or not name.strip():
        raise parameterMissing("Name is required")
    name = name.strip()[:64]
    comment = comment.strip()[:100] if comment and comment.strip() else None

    if vote_type not in ("in", "out", "maybe"):
        raise incorrectParameter("vote must be 'in', 'out', or 'maybe'")

    chat_id, _, rc_pre = _resolve_rc(token)
    rc_id = rc_pre.id

    is_real_user = isinstance(tg_user_id, int) and tg_user_id > 0

    from utils.text import clean_guest_text
    member_info = db.get_member_display_info(chat_id, tg_user_id) if is_real_user else None
    if member_info and member_info.get("first_name"):
        # Prefer the canonical Telegram first_name and username stored in
        # chat_members over whatever the client submitted.
        name = member_info["first_name"]
        username = member_info.get("username") or username
    else:
        # The name is whatever the browser sent — a guest's, or a first-time
        # verified voter's with no bot history yet. It is about to be posted
        # into the Telegram group by the bot, so it gets the checks any text
        # from an unidentified visitor gets (see clean_guest_text).
        name = clean_guest_text(name, "name")
        if not name:
            raise parameterMissing("Name is required")
        if member_info:
            username = member_info.get("username") or username
    if not is_real_user:
        if comment:
            comment = clean_guest_text(comment, "comment") or None
        # The name the vote will be recorded under: the group's spelling
        # (this list, else its history — services/proxy._known_spelling), so
        # the status, notice and approval check below find the same entry.
        name = proxy_svc.guest_spelling(chat_id, rc_pre, name)

    # A group that approves its members only takes web votes from them.
    from services.local_groups import gate_web_vote
    gate_web_vote(chat_id, tg_user_id if is_real_user else None, member_info, name)

    from exceptions import alreadyInList, duplicateProxy, repeatlyName
    from services import voting as voting_svc
    from services.common import fill_waitlist_slots, require_own_name, resolve_rollcall_by_id_or_raise

    vote_result = None
    replaced = None
    extra_promoted = []
    # One lock hold for the whole vote, and the rollcall found by its db id
    # inside it. This used to resolve the token to a POSITION up front and
    # vote by that position later — a vote racing /erc or the scheduler's
    # auto-close landed in whichever rollcall slid into the old number.
    async with manager.get_chat_write_lock(chat_id):
        rc_index, rc = resolve_rollcall_by_id_or_raise(chat_id, rc_id, manager)
        if is_real_user:
            # Before their old guest entry goes: a refused vote changes nothing.
            require_own_name(chat_id, rc, tg_user_id, voting_svc._shown_name(chat_id, tg_user_id, name),
                             username, own_guest=True)
            replaced = _drop_own_web_guest_entry(rc, chat_id, tg_user_id, name)
        try:
            if is_real_user:
                # Real Telegram user identified via a signed token — vote as
                # their actual user_id so stats, ghost tracking, and
                # is_proxy=false all work correctly.
                fn = {"in": voting_svc.vote_in_locked, "out": voting_svc.vote_out_locked,
                      "maybe": voting_svc.vote_maybe_locked}[vote_type]
                vote_result = fn(chat_id, tg_user_id, name, username, comment, rc_index, rc_id)
            else:
                # Guest / external user — proxy entry identified by display name.
                # Owner 0 marks it as self-entered on the web (see
                # _drop_own_web_guest_entry).
                fn = {"in": proxy_svc.set_in_for_locked, "out": proxy_svc.set_out_for_locked,
                      "maybe": proxy_svc.set_maybe_for_locked}[vote_type]
                vote_result = fn(chat_id, 0, "web", name, comment, rc_index, rc_id)
        except (duplicateProxy, repeatlyName):
            # Proxy double-tap — treat as idempotent.
            pass
        except alreadyInList:
            # A verified user who is already IN/OUT sees the same "already"
            # message as from the bot — unless this vote just replaced their
            # own guest entry, which is a real change the caller must report.
            if not replaced:
                raise
        finally:
            if replaced:
                # The removed guest may have held an IN slot.
                extra_promoted = fill_waitlist_slots(rc)
                rc.save()

    # Someone without Telegram who votes as themselves is a member from now
    # on: there's no bot in their life to notice them, so this is where the
    # group learns who they are (name, stats, the members list).
    from identity_space import is_local_user
    if is_real_user and member_info is None and is_local_user(tg_user_id) and vote_result is not None:
        db.upsert_chat_member(chat_id, tg_user_id, name)

    # Re-resolve so we return the updated state
    _, _, rc = _resolve_rc(token)
    out = _serialize_web_rollcall(rc)
    # Where the vote actually landed, so the group notice can say WAITING
    # for an IN on a full game (it said "→ IN" for someone on the waitlist),
    # and whether anything changed at all: a guest's repeat tap is swallowed
    # as idempotent above and must not be announced to the group again.
    me = tg_user_id if is_real_user else name
    out["voter_status"] = next(
        (status for lst, status in ((rc.inList, "in"), (rc.waitList, "waitlist"),
                                    (rc.outList, "out"), (rc.maybeList, "maybe"))
         if any(u.user_id == me for u in lst)), None)
    out["changed"] = vote_result is not None or replaced is not None
    # Only the note changed (already in that list): the group hears "note
    # updated", not a fresh "→ IN".
    out["note_only"] = bool(vote_result and vote_result.get("note_only")) and replaced is None
    # Carried out-of-band (the route pops it) so the caller can announce the
    # waitlist→IN promotion this vote caused. Without it a web /out frees a
    # slot and the promoted member is never told.
    promoted = vote_result.get("promoted") if isinstance(vote_result, dict) else None
    out["promoted"] = ([promoted] if promoted else []) + list(extra_promoted)
    # Also out-of-band: the stale guest entry this verified vote replaced, so
    # the route can say so in the group (a removal nobody announces is a
    # member silently vanishing from the list).
    out["replaced_guest"] = replaced
    # And the name the vote was actually recorded under — the member's
    # Telegram name, or the guest's name after clean_guest_text — so the
    # group notice shows that rather than the raw text the browser sent.
    out["voter_name"] = name
    return out


# ── Group token (permanent per-group URL) ────────────────────────────────────

def get_group_web_token(chat_id: int) -> str:
    """Return (and lazily generate) the permanent group web token for a chat."""
    chat = db.get_or_create_chat(chat_id)
    return chat["group_web_token"]


def _activity_of(chat: dict) -> str:
    from services.lineup import activity_of
    return activity_of(chat)


def _is_local_chat(chat_id) -> bool:
    from identity_space import is_local_chat
    return is_local_chat(chat_id)


def get_rollcalls_by_group_token(group_token: str) -> dict:
    """
    Return all active rollcalls and upcoming scheduled templates for the group.

    Returns {"group_token": ..., "rollcalls": [...], "upcoming": [...]}.
    Raises incorrectParameter if the token is unknown.
    """
    if not group_token:
        raise parameterMissing("Group token is required")
    chat = db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise incorrectParameter("This group link is invalid.")
    chat_id = chat["chat_id"]
    rollcalls = manager.get_rollcalls(chat_id)

    # Route through templates_svc.list_templates (not db.get_templates directly):
    # schedule_enabled is a SQLite TEXT column, so a disabled schedule can be
    # stored as the STRING "0" — a naive `if t.get("schedule_enabled")` treats
    # that as truthy (any non-empty string is truthy in Python) and a paused
    # template would still show as "upcoming" on the web page even though
    # /schedules correctly shows it disabled. list_templates already applies
    # the safe string-aware normalization used by every Telegram-facing path.
    templates = _list_templates(chat_id)
    upcoming = [
        {
            "name": t["name"],
            "title": t.get("title"),
            "schedule_day": t.get("schedule_day"),
            "schedule_time": t.get("schedule_time"),
            "recurrence_type": t.get("recurrence_type") or "weekly",
            "next_open_at": t.get("next_open_at"),
            "event_day": t.get("event_day"),
            "event_time": t.get("event_time"),
            "location": t.get("location"),
            "fee": t.get("fee"),
            "limit": t.get("limit"),
        }
        for t in templates
        # schedule_day is None for a daily recurring template (no weekday to
        # match) — don't require it, only require schedule_enabled+time.
        if t.get("schedule_enabled") and t.get("schedule_time")
        and (t.get("schedule_day") or t.get("recurrence_type") == "daily")
    ]

    # One-time entries (Schedule -> Once) — same shared resolver the web
    # page's own "Scheduled (one-time)" section and /schedules use, so this
    # list can't silently drift out of sync with either of them.
    for p in _tmpl_svc.list_pending_once(chat_id):
        upcoming.append({
            "name": p["title"],
            "title": p.get("display_title") or p["title"],
            "schedule_day": None,
            "schedule_time": None,
            "recurrence_type": "once",
            "event_day": None,
            "event_time": None,
            "location": p.get("location"),
            "fee": p.get("fee"),
            "limit": p.get("limit"),
            "scheduled_at": p["scheduled_at"],
            "next_open_at": p["scheduled_at"],
        })

    return {
        "group_token": group_token,
        "group_name": chat.get("group_name") or "",
        "rollcalls": [_serialize_web_rollcall(rc) for rc in rollcalls],
        "upcoming": upcoming,
        "shh_mode": bool(chat.get("shh_mode", False)),
        "dues_enabled": bool(chat.get("dues_enabled", False)),
        "currency": __import__("money").meta(chat["chat_id"]),
        "bot_username": db.get_system_config("bot_username") or "",
        "timezone": chat.get("timezone") or "Asia/Kolkata",
        "admin_rights": bool(chat.get("admin_rights", False)),
        "ghost_tracking_enabled": bool(chat.get("ghost_tracking_enabled", True)),
        "absent_limit": int(chat.get("absent_limit") or 1),
        "vote_digest_hours": int(chat.get("vote_digest_hours") or 0),
        "weather_alerts": bool(int(chat.get("weather_alerts") or 0)),
        "late_tagging": not int(chat.get("late_tags_off") or 0),
        "teams_enabled": bool(int(chat.get("teams_enabled") or 0)),
        "sport": chat.get("sport") or None,
        "activity": _activity_of(chat),
        "join_approval": bool(int(chat.get("join_approval") or 0)),
        "buzz_mute_after": 3 if chat.get("buzz_mute_after") is None else int(chat.get("buzz_mute_after") or 0),
        "web_only": _is_local_chat(chat.get("chat_id")),
    }
