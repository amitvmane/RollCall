"""
Achievement badges — milestone detection at rollcall close.

Computed from the same numbers /stats and the leaderboard show
(services.identity.identity_stats): games PLAYED — completed, not cancelled,
not marked a no-show — with guest names merged into a member counted as theirs.
It used to read raw user_id rows, so a cancelled game counted, a merged
member's guest games didn't, and "game #10" could land on someone's real 9th.

A badge fires only on the session where the milestone is exactly hit.

Framework-agnostic: returns announcement strings; adapters decide how to post.
"""
import logging

import db as _db

STREAK_MILESTONES = (5, 10, 25, 50)
GAMES_MILESTONES = (10, 25, 50, 100, 200)


def _canonical_key(chat_id: int, uid, name: str) -> tuple:
    from services.identity import resolve_canonical
    c = (resolve_canonical(chat_id, user_id=uid) if uid is not None
         else resolve_canonical(chat_id, proxy_name=name))
    return ("u", c["user_id"]) if c["kind"] == "user" else ("p", (c["proxy_name"] or "").lower())


def _games_milestone_once(chat_id: int, key: tuple, games: int) -> bool:
    """True the first time this person reaches this games milestone.

    "Games played" can step back — a no-show is marked after the game it was
    announced at — and then reach the same number again a game later. A
    streak may legitimately be hit twice; a games milestone is a one-off, so
    it is remembered (system_config, no schema) and never repeated.
    """
    stamp = f"milestone_games:{chat_id}:{key[0]}:{key[1]}:{games}"
    if _db.get_system_config(stamp):
        return False
    _db.set_system_config(stamp, "1")
    return True


def collect_badges(chat_id: int, in_members: list) -> list:
    """Milestones members just hit: [{"kind": "games"|"streak", "n", "name"}].

    in_members — [(user_id_or_None, display_name)] for the final IN list of a
    just-ended rollcall. Must be called AFTER the DB end-rollcall commit so
    the counts include the current game. render() turns them into one post.
    """
    from services import guest_ids
    from services.identity import identity_stats
    hits = []
    seen = set()
    for uid, name in in_members:
        try:
            uid = uid if isinstance(uid, int) and uid > 0 else None
            key = _canonical_key(chat_id, uid, name)
            if key in seen:           # member + their merged guest name both IN
                continue
            seen.add(key)
            if key[0] == "p" and guest_ids.nobody({"kind": "proxy", "proxy_name": key[1]}):
                continue              # "+1": someone else each game
            stats = (identity_stats(chat_id, user_id=uid) if uid is not None
                     else identity_stats(chat_id, proxy_name=name))
            streak = stats["current_streak"]
            games = stats["sessions_attended"]

            if games in GAMES_MILESTONES and _games_milestone_once(chat_id, key, games):
                hits.append({"kind": "games", "n": games, "name": name})
            if streak in STREAK_MILESTONES:
                hits.append({"kind": "streak", "n": streak, "name": name})
        except Exception:
            logging.exception("collect_badges failed for member %s", name)
    return hits


def ordinal(n: int) -> str:
    """1st, 2nd, 3rd, 4th … 11th, 12th, 13th … 21st, 100th."""
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _and(names: list) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def render(hits: list, title: str = "") -> str | None:
    """One post for a game's milestones, grouped by milestone — biggest
    first, games played before streaks — instead of a line per player:

        🎉 Milestones — 'Sunday Football'
        🏅 50th game with the group: Raj
        🔥 5 games in a row: Ravi, Amit and Neha

    None when nobody hit one. Plain text (names are never Markdown)."""
    if not hits:
        return None
    groups: dict = {}
    for h in hits:
        groups.setdefault((h["kind"], int(h["n"])), []).append(h["name"])
    order = sorted(groups, key=lambda k: (k[0] != "games", -k[1]))
    lines = ["🎉 Milestones" + (f" — '{title}'" if title else "")]
    for kind, n in order:
        label = (f"🏅 {ordinal(n)} game with the group" if kind == "games"
                 else f"🔥 {n} games in a row")
        lines.append(f"{label}: {_and(groups[(kind, n)])}")
    return "\n".join(lines)
