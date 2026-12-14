"""Late arrivals — who came after the game's start, marked after it ends.

One record per player per game (`late_arrivals`), set by admins in the
post-game review: each IN player is ✅ on time (the default — a skipped or
half-done review never blames anyone), ⏰ late, or 👻 a no-show (the
existing ghost record). In dues groups the penalty panel's late tiers
(time-based, money) write the same record, so nobody marks twice.

Kept apart from "late drops" (switched to OUT close to game time — a vote).

When the admin presses Done, the group gets one playful post tagging the
late players and the no-shows (on for every group; `/late_tags off` sets
`chats.late_tags_off`); a guest tags whoever added them. Nothing is posted
before Done, and nothing when nobody was late or a no-show.
"""
from __future__ import annotations

import hashlib
import html

import db

LATE_EMOJI = ("🐢", "🦥", "🐌", "😴", "🛌", "🚶", "⌛")

# "You're late" GIFs chosen by the owner (2026-12-14), each checked by hand
# (all animated GIFs, 32 KB–1.4 MB, well under Telegram's 20 MB for a file
# sent by URL). One is picked at random for the tag post when anyone was
# late, the post as its caption. Telegram fetches the URL itself; if that
# fails, the post goes out as text. tests/test_late_gifs_live.py re-checks
# every URL is still a GIF (network; skipped offline).
LATE_GIFS = (
    "https://media.giphy.com/media/8hm5dN7i1iyu9bn7HG/giphy.gif",    # hooded figure: YOU'RE LATE
    "https://media.giphy.com/media/MXjkDOaUjZJHD6kVTx/giphy.gif",    # gnome: YOU ARE SO LATE
    "https://media.giphy.com/media/jeZB670XGtRujeK97Z/giphy.gif",    # viking penguin: YOU'RE LATE!
    "https://media.giphy.com/media/HAziL1WQw7cXtug7lQ/giphy.gif",    # grumpy cat: Too late
    "https://media.giphy.com/media/muJtjFtlHcJoYRJI2Z/giphy.gif",    # tapping the watch
    "https://media1.tenor.com/m/fFWEldpRMXsAAAAC/despicable-me-box-of-shame.gif",  # box of shame
)


def anyone_late(rollcall_id: int, ghost_ids: set) -> bool:
    """Someone marked late who isn't also a no-show — the GIF's cue."""
    ghost_keys = {who_key(g if isinstance(g, int) else None, g if isinstance(g, str) else None)
                  for g in ghost_ids}
    return bool(late_keys(rollcall_id) - ghost_keys)
GHOST_EMOJI = ("👻", "🫥", "🙈", "🕳️")


def who_key(user_id=None, proxy_name=None) -> str:
    """'u<id>' for a member, 'p<lower name>' for a guest (as team sheets)."""
    if isinstance(user_id, int) and not isinstance(user_id, bool):
        return f"u{user_id}"
    return "p" + (proxy_name or "").strip().lower()


def late_keys(rollcall_id: int) -> set[str]:
    return {r["who_key"] for r in db.get_late_arrivals(rollcall_id)}


def set_late(chat_id: int, rollcall_id: int, *, user_id=None, proxy_name=None,
             late: bool, marked_by: int) -> None:
    key = who_key(user_id, proxy_name)
    if late:
        db.set_late_arrival(chat_id, rollcall_id, key,
                            user_id if key.startswith("u") else None,
                            None if key.startswith("u") else proxy_name, marked_by)
    else:
        db.clear_late_arrival(rollcall_id, key)


def tagging_on(chat_id: int) -> bool:
    return not int((db.get_or_create_chat(chat_id) or {}).get("late_tags_off") or 0)


def set_tagging(chat_id: int, on: bool, admin_uid: int, admin_name: str) -> str:
    db.update_chat_settings(chat_id, late_tags_off=0 if on else 1)
    db.log_admin_action(chat_id, admin_uid, admin_name, "late_tagging", details="on" if on else "off")
    return ("⏰ Late tags on: after the post-game review, late players and no-shows get a "
            "friendly tag in the group." if on else "⏰ Late tags off — marks are still recorded.")


def _emoji(pool, seed: str) -> str:
    return pool[int(hashlib.sha1(seed.encode()).hexdigest(), 16) % len(pool)]


def _tag_member(chat_id: int, user_id: int, name: str, username) -> str:
    """@username, else a name link — never a tg:// link for an app-local id
    (identity_space: those don't exist in Telegram)."""
    if username:
        return "@" + html.escape(str(username).lstrip("@"))
    try:
        from identity_space import is_local_id
        local = is_local_id(user_id)
    except Exception:
        local = user_id >= 2 ** 52
    if local:
        return html.escape(name)
    return f'<a href="tg://user?id={int(user_id)}">{html.escape(name)}</a>'


def _who(chat_id: int, u: dict) -> str:
    if u.get("user_id") is not None:
        return _tag_member(chat_id, int(u["user_id"]), u.get("first_name") or "Player", u.get("username"))
    name = html.escape(u.get("proxy_name") or "Guest")
    owner = u.get("proxy_owner_id")
    if isinstance(owner, int) and owner > 0:
        info = db.get_member_display_info(chat_id, owner) or {}
        return f"{name} (added by {_tag_member(chat_id, owner, info.get('first_name') or 'their host', info.get('username'))})"
    return name


def tag_post(chat_id: int, rollcall_id: int, title: str, ghost_ids: set) -> str | None:
    """The post (HTML) after the review: late players and no-shows, each
    with a meme emoji (stable per game and person). None when the group
    switched it off or nobody was late or a no-show."""
    if not tagging_on(chat_id):
        return None
    late = late_keys(rollcall_id)
    people = db.get_rollcall_in_users(rollcall_id) + db.get_rollcall_out_users(rollcall_id)
    late_lines, ghost_lines, seen = [], [], set()
    for u in people:
        key = who_key(u.get("user_id"), u.get("proxy_name"))
        if key in seen:
            continue
        seen.add(key)
        ident = u.get("proxy_name") if u.get("user_id") is None else u.get("user_id")
        if ident in ghost_ids:
            ghost_lines.append(f"{_who(chat_id, u)} {_emoji(GHOST_EMOJI, f'{rollcall_id}{key}')}")
        elif key in late:
            late_lines.append(f"{_who(chat_id, u)} {_emoji(LATE_EMOJI, f'{rollcall_id}{key}')}")
    if not late_lines and not ghost_lines:
        return None
    head = f"📋 After '{html.escape(title)}':" if title else "📋 After the game:"
    out = [head]
    if late_lines:
        out.append("⏰ Late: " + ", ".join(late_lines))
    if ghost_lines:
        out.append("👻 No-show: " + ", ".join(ghost_lines))
    return "\n".join(out)
