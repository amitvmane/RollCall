"""
Common helpers for the service layer.

Pure functions that translate between the manager's in-memory objects
(RollCall, User) and the dicts that services return. Adapters consume
these dicts.
"""

from typing import Optional

from exceptions import incorrectParameter, nameTaken
from models import RollCall, User


MAX_ROLLCALLS_PER_CHAT = 3
MAX_IN_LIMIT = 1000


def check_in_limit(limit) -> None:
    """The one rule for an IN cap typed or sent from any surface (0 = none).
    A number past what a database holds used to end in "something went wrong"."""
    if limit is not None and not 0 <= limit <= MAX_IN_LIMIT:
        raise incorrectParameter(f"The limit must be between 1 and {MAX_IN_LIMIT}, or 0 for no limit.")


# A vote comment is shown on the panel next to the name, for everyone. The
# web/REST schemas always capped it at 100; the chat commands didn't, so one
# "/in <4,000 characters>" pushed the panel past Telegram's message limit and
# every later panel edit failed for the whole group. Capped here, where every
# surface's vote passes through.
MAX_COMMENT_LEN = 100


def require_own_name(chat_id: int, rc: RollCall, user_id, name: str, username: Optional[str] = None,
                     own_guest: bool = False) -> None:
    """Refuse someone new on this rollcall whose name somebody else on it has
    (any capitals) when nothing would tell the two apart (owner, 2026-12-30):
    a member without a username, or a guest. nameTaken says what to do.

    Whoever is on one of its lists already may go on changing their answer.
    own_guest: a guest entry they left on the web themselves is about to be
    replaced by this vote, so it isn't somebody else."""
    if any(u.user_id == user_id for u in rc.allNames):
        return
    others = [u for u in _namesakes(rc, user_id, name)
              if not (own_guest and isinstance(u.user_id, str) and rc.get_proxy_owner(u.user_id) == 0)]
    if not others:
        return
    if isinstance(user_id, str):
        handle = next((u.username for u in others if u.username), None)
        raise nameTaken(f'{name} is already on this list. Use a different name, like "{name}-K"'
                        + (f", or @{handle} if you mean the member." if handle else "."))
    if username or known_username(chat_id, rc, user_id, name):
        return
    from identity_space import is_local_user
    raise nameTaken(f"Not added: another {name} is on this list. " + (
        "Ask an admin to rename you (Admin → Rename people), then vote again." if is_local_user(user_id) else
        "Set a username in Telegram (Settings → Username) and vote again, or ask an admin to /rename you."))


def _namesakes(rc: RollCall, user_id, name: str) -> list:
    want = (name or "").strip().casefold()
    return [u for u in rc.allNames if u.user_id != user_id and str(u.first_name or "").strip().casefold() == want]


def known_username(chat_id: int, rc: RollCall, user_id, name: str) -> Optional[str]:
    """A member's username for a caller that didn't send one (the API), looked
    up only when a namesake is on the list: their label needs it."""
    if isinstance(user_id, str) or not _namesakes(rc, user_id, name):
        return None
    import db
    return (db.get_member_display_info(chat_id, user_id) or {}).get("username")


def clean_comment(comment) -> str:
    return (comment or "")[:MAX_COMMENT_LEN]


def serialize_user(u: User) -> dict:
    """Convert a User into a plain dict adapters can format or JSON-encode."""
    return {
        "user_id": u.user_id,
        "name": u.name,
        "username": u.username,
        "comment": getattr(u, "comment", "") or "",
        "is_proxy": not isinstance(u.user_id, int),
    }


def serialize_rollcall(rc: RollCall, rc_index: int) -> dict:
    """
    Convert a RollCall into a JSON-friendly dict.

    rc_index is the 0-based position; the returned dict exposes a 1-based
    `number` (matching how rollcalls are addressed in commands like
    `/in ::2`) plus a `rc_index` for internal use.
    """
    return {
        "id": getattr(rc, "id", None),
        "number": rc_index + 1,
        "rc_index": rc_index,
        "title": rc.title,
        "in_list": [serialize_user(u) for u in rc.inList],
        "out_list": [serialize_user(u) for u in rc.outList],
        "maybe_list": [serialize_user(u) for u in rc.maybeList],
        "wait_list": [serialize_user(u) for u in rc.waitList],
        "in_count": len(rc.inList),
        "out_count": len(rc.outList),
        "maybe_count": len(rc.maybeList),
        "wait_count": len(rc.waitList),
        "limit": getattr(rc, "inListLimit", None),
        "location": getattr(rc, "location", None),
        "event_fee": getattr(rc, "event_fee", None),
        "individual_fee": getattr(rc, "individual_fee", None),
        "timezone": getattr(rc, "timezone", None),
        "finalize_date": rc.finalizeDate.isoformat() if getattr(rc, "finalizeDate", None) else None,
        "reminder_hours": getattr(rc, "reminder", None),
    }


def parse_rc_number_suffix(text: str) -> tuple[int, str]:
    """
    Extract a trailing `::N` rollcall index from a command's text.

    Returns (rc_index_0_based, text_without_suffix).
    If no suffix is found, returns (0, text).
    Raises ValueError if the suffix is present but malformed.

    Adapters (bot handlers) use this to peel `/in foo ::2` into
    rc_index=1 + "foo".
    """
    if not text:
        return 0, text
    parts = text.strip().split()
    if not parts:
        return 0, text
    last = parts[-1]
    if not last.startswith("::"):
        return 0, text
    try:
        n = int(last[2:])
    except ValueError as e:
        raise ValueError(f"Invalid rollcall suffix: {last!r}") from e
    if n <= 0:
        raise ValueError(f"Rollcall number must be positive: {last!r}")
    return n - 1, " ".join(parts[:-1])


def ensure_rc_number(chat_id: int, rc_number: int, mgr=None) -> None:
    """Raise if `rc_number` (0-based) isn't an open rollcall in this chat.

    The handler-layer twin of `resolve_rollcall_or_raise`, for commands that
    validate an explicit `::N` suffix before doing any work. It was 17 copies
    across four handler modules, and they had already split into two variants
    — five of them omitted the lower-bound check.

    Handlers pass their own `manager` rather than letting this resolve one:
    the module-level alias is what the handler test suite patches, so taking
    it as an argument keeps the check honest about which state it read.
    """
    from exceptions import incorrectParameter

    if mgr is None:
        from rollcall_manager import manager as mgr

    rollcalls = mgr.get_rollcalls(chat_id)
    if rc_number < 0 or len(rollcalls) < rc_number + 1:
        raise incorrectParameter(
            "The rollcall number doesn't exist, check /rollcalls to see all rollcalls"
        )


def resolve_rollcall_or_raise(chat_id: int, rc_number: int):
    """
    Fetch the rollcall at rc_number (0-based) from the manager, raising the
    same curated exceptions handlers already raise so error messages are
    consistent across adapters.
    """
    from exceptions import rollCallNotStarted, incorrectParameter
    from rollcall_manager import manager

    rollcalls = manager.get_rollcalls(chat_id)
    if len(rollcalls) == 0:
        raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")
    if rc_number < 0 or rc_number >= len(rollcalls):
        raise incorrectParameter(
            "The rollcall number doesn't exist, check /rollcalls to see all rollcalls"
        )
    rc = manager.get_rollcall(chat_id, rc_number)
    if rc is None:
        # Defensive — manager.get_rollcalls() said it exists, but a race
        # with /erc could have removed it. Treat as not-active for the user.
        raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")
    return rc


ROLLCALL_CLOSED_MSG = (
    "That rollcall has already closed — it was ended or cancelled. "
    "Check /rollcalls for the ones still open."
)


def rc_db_id(rc):
    """The rollcall's database id (`.id`, or the legacy `.db_id` alias)."""
    return getattr(rc, "id", None) or getattr(rc, "db_id", None)


def _tz(name):
    """The rollcall's timezone; a bad stored value falls back to IST rather
    than breaking every panel of that group."""
    import pytz
    try:
        return pytz.timezone(name or "Asia/Kolkata")
    except Exception:
        return pytz.timezone("Asia/Kolkata")


# Longest a title / location / fee may be. A panel is one Telegram message
# (4096 chars); a pasted essay in one field made every panel post fail.
TEXT_LIMITS = {"title": 200, "location": 300, "fee": 100}


def cap_text(value, field: str):
    """Refuse an over-long title/location/fee with a clear message."""
    if value is None:
        return value
    limit = TEXT_LIMITS[field]
    if len(str(value).strip()) > limit:
        from exceptions import incorrectParameter
        raise incorrectParameter(f"The {field} is too long (max {limit} characters).")
    return value


def game_time(rc):
    """When the game is (the rollcall's close time), timezone-aware, or None.
    A naive finalizeDate is the group's local time."""
    when = getattr(rc, "finalizeDate", None)
    if when is None:
        return None
    if when.tzinfo is None:
        when = _tz(getattr(rc, "timezone", None)).localize(when)
    return when


def rollcall_details(rc) -> list[tuple[str, str]]:
    """THE details of a rollcall wherever it is shown in full — the panel,
    the end-of-game summary, team sheets, publish, /lineup, Copy text,
    reminders: [(emoji, text)] for when, where, the fee and how many are IN
    (of the limit, and waiting). Only what is set; one list, so no two
    places can show a game differently."""
    out = []
    when = game_time(rc)
    if when is not None:
        local = when.astimezone(_tz(getattr(rc, "timezone", None)))
        out.append(("🗓", local.strftime("%a %d %b %Y, %I:%M %p")))
    loc = str(getattr(rc, "location", None) or "").strip()
    if loc:
        out.append(("📍", loc))
    fee = getattr(rc, "event_fee", None)
    if fee not in (None, ""):
        out.append(("💰", f"Fee {fee}"))
    limit = getattr(rc, "inListLimit", None)
    n_in = len(getattr(rc, "inList", None) or [])
    waiting = len(getattr(rc, "waitList", None) or [])
    count = f"{n_in}/{limit} IN" if limit else f"{n_in} IN"
    out.append(("👥", count + (f" · {waiting} waiting" if waiting else "")))
    return out


def rollcall_details_text(rc) -> str:
    """rollcall_details as lines for a Telegram message or caption."""
    return "\n".join(f"{e} {t}" for e, t in rollcall_details(rc))


def rollcall_number(rc) -> Optional[int]:
    """The rollcall's display number (ID 1, 2…) right now, or None."""
    try:
        idx = find_rollcall_index(rc.chat_id, rc_db_id(rc))
    except Exception:
        return None
    return None if idx is None else idx + 1


def rollcall_name(rc, number: Optional[int] = None) -> str:
    """How a message names a rollcall: 'Title' (ID: n)."""
    number = number if number is not None else rollcall_number(rc)
    title = rc.title if getattr(rc, "title", None) and rc.title != "<Empty>" else "this game"
    return f"'{title}'" + (f" (ID: {number})" if number else "")


def find_rollcall_index(chat_id: int, rollcall_id, mgr=None):
    """0-based position of the OPEN rollcall whose db id is `rollcall_id`,
    or None if it has ended, been cancelled, or never existed here."""
    if rollcall_id is None:
        return None
    if mgr is None:
        from rollcall_manager import manager as mgr
    for idx, rc in enumerate(mgr.get_rollcalls(chat_id)):
        if rc_db_id(rc) == rollcall_id:
            return idx
    return None


def resolve_rollcall_by_id_or_raise(chat_id: int, rollcall_id, mgr=None):
    """Return (rc_index_0based, rc) for the open rollcall with this db id.

    THE way to act on a rollcall someone picked earlier. Positions shift —
    ending or cancelling #1 renumbers #2 to #1 — so a panel button, a
    confirmation prompt or a web page that captured "#2" before that and
    resolves it afterwards lands on a DIFFERENT rollcall. A db id can't drift:
    either the rollcall is still open and this finds where it is now, or it
    has closed and this refuses. Call it INSIDE the chat write lock; the
    answer is only true while that is held.

    Raises rollCallClosed (a curated rollCallNotStarted) when it's gone.
    """
    from exceptions import rollCallClosed

    if mgr is None:
        from rollcall_manager import manager as mgr
    if rollcall_id is not None:
        for idx, rc in enumerate(mgr.get_rollcalls(chat_id)):
            if rc_db_id(rc) == rollcall_id:
                return idx, rc
    raise rollCallClosed(ROLLCALL_CLOSED_MSG)


def resolve_rollcall_ref(chat_id: int, rc_number: int, rollcall_id=None):
    """Return (rc_index_0based, rc): by db id when one is given (see
    resolve_rollcall_by_id_or_raise), else by the 0-based position — the
    behaviour callers that only ever had a number (`/in ::2`, REST paths)
    already rely on."""
    if rollcall_id is not None:
        return resolve_rollcall_by_id_or_raise(chat_id, rollcall_id)
    return rc_number, resolve_rollcall_or_raise(chat_id, rc_number)


def record_promotion_stats(chat_id: int, rc_db_id, user_id) -> None:
    """Count one waitlist→IN promotion.

    A promotion is a real IN, so it bumps `total_in` alongside the
    `total_waiting_to_in` counter that makes it visible in /stats. Proxies
    have string ids and no stats row, so they are skipped.

    Every path that promotes calls this — `addOut`/`addMaybe` via the voting
    and proxy services, `set_wait_limit`, and `fill_waitlist_slots`. It used
    to be six hand-written copies of the same three lines.
    """
    from db import increment_rollcall_stat, increment_user_stat

    if chat_id is None or rc_db_id is None or not isinstance(user_id, int):
        return
    increment_user_stat(chat_id, user_id, "total_waiting_to_in")
    increment_user_stat(chat_id, user_id, "total_in")
    increment_rollcall_stat(rc_db_id, "total_in")


def fill_waitlist_slots(rc) -> list:
    """
    Promote waitlisters into any free IN slots and return them serialized.

    The promotion rule lives in three places that each free a slot:
    `addOut`/`addMaybe` (a member leaves), `set_limit` (the cap moves), and
    here (a member is removed outright). Deletion is the one path that does
    NOT go through a vote, so without this the IN list silently sits under
    its cap and the waitlist never drains — see
    `services.admin.delete_user_from_rollcall`.

    Caller is responsible for `rc.save()`; user rows are persisted here.
    """
    if rc.inListLimit is None:
        return []

    limit = int(rc.inListLimit)
    slots = limit - len(rc.inList)
    if slots <= 0 or not rc.waitList:
        return []

    moving = rc.waitList[:slots]
    rc_db_id = getattr(rc, "db_id", None) or getattr(rc, "id", None)
    chat_id = getattr(rc, "chat_id", None)
    with rc.all_or_nothing():
        rc.inList.extend(moving)
        rc.waitList = rc.waitList[slots:]
        for u in moving:
            rc._save_user_to_db(u, "in")
    for u in moving:
        record_promotion_stats(chat_id, rc_db_id, u.user_id)

    return [serialize_user(u) for u in moving]
