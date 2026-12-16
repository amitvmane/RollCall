"""
Teams for a rollcall — split the IN list into 2–4 teams.

Opt-in per group (chats.teams_enabled, off by default): an admin turns
teams on with /teams on or the web setting. While off there is no panel
button or web card, and every action here refuses.

Rules (agreed 2026-11-20):
  - A first split is random and as even as possible (7 vs 6 is fine).
    Reshuffle draws a new random split.
  - Anyone in the group may make teams (any number), reshuffle and move
    players until the teams are locked. Lock/unlock and publish are an
    admin's (user decision 2026-11-22); teams also lock on their own once
    the game time passes (an admin unlock overrides that).
  - Only IN players (members and guests) are on the sheet. Someone who drops
    is taken off with no reshuffle; whoever is newly IN — a waitlist
    promotion or a late vote — joins the smallest team, which is the gap the
    drop left.
  - Moves are silent. Publish (admin) posts the teams to the group.
  - Every publish is saved as a version (v1, v2…); a republish says what
    changed since the last one. Anyone who may edit can restore a saved
    version while the teams are unlocked — the undo for a mistaken
    reshuffle or a prank. Only the newest db.TEAM_VERSIONS_KEPT are kept,
    an admin can clear them, and they go when the rollcall ends.
  - Every change (made, reshuffled, moved, swapped, locked, published,
    restored, versions cleared) is written to the activity log
    (admin_actions, action_type 'teams') with who did it. Arranging spots on
    the pitch is not logged one drag at a time; a restore puts spots back too.

The sheet lives in rollcall_teams; teams_count / teams_locked /
teams_published_at on the rollcall row. Reading never writes: view() works
out the current sheet against the IN list in memory, and every mutation
saves that same reconciled sheet before changing it.

Mutations must run under manager.get_chat_write_lock(chat_id) — callers
re-find the rollcall inside the lock, as for votes.
"""

from __future__ import annotations

import logging
import random
from datetime import datetime, timezone

import db
from exceptions import incorrectParameter, insufficientPermissions
from services.common import game_time, rc_db_id

MIN_TEAMS = 2
MAX_TEAMS = 4
DEFAULT_TEAMS = 2

LABELS = ["A", "B", "C", "D"]
EMOJI = ["🔴", "🔵", "🟢", "🟡"]

# teams_locked: 0 = automatic (locks at game time), 1 = locked by an admin,
# -1 = unlocked by an admin (stays editable after game time).
_AUTO, _LOCKED, _UNLOCKED = 0, 1, -1


OFF_MESSAGE = ("Teams are off for this group — an admin can turn them on with /teams on "
               "(or /sport game, /sport football, /sport cricket).")


def enabled(chat_id: int) -> bool:
    return bool(int(db.get_or_create_chat(chat_id).get("teams_enabled") or 0))


def set_enabled(chat_id: int, on: bool, admin_user_id: int, admin_name: str) -> dict:
    db.update_chat_settings(chat_id, teams_enabled=1 if on else 0)
    db.log_admin_action(chat_id, admin_user_id, admin_name, "teams_enabled", details="on" if on else "off")
    return {"teams_enabled": on}


def _require_enabled(rc) -> None:
    if not enabled(rc.chat_id):
        raise incorrectParameter(OFF_MESSAGE)


def who_key(user) -> str:
    """A player's identity on the sheet: 'u<id>' for a member, 'p<name>' for
    a guest (guests are keyed by name, case-insensitively, as in stats)."""
    if isinstance(user.user_id, int):
        return f"u{user.user_id}"
    return "p" + str(user.user_id).strip().lower()


def _players(rc) -> list[tuple[str, str]]:
    return [(who_key(u), u.name) for u in rc.inList]


def _meta(rc) -> dict:
    row = db.get_rollcall(rc_db_id(rc)) or {}
    return {
        "count": int(row.get("teams_count") or 0),
        "lock_flag": int(row.get("teams_locked") or 0),
        "published_at": row.get("teams_published_at"),
    }


def _locked(rc, lock_flag: int, now: datetime | None = None) -> tuple[bool, str | None]:
    if lock_flag == _LOCKED:
        return True, "admin"
    if lock_flag == _UNLOCKED:
        return False, None
    when = game_time(rc)
    if when is not None and (now or datetime.now(timezone.utc)) >= when:
        return True, "game"
    return False, None


def _reconcile(rc, count: int) -> tuple[list[dict], list[str], list[dict]]:
    """The sheet as it should be now: (rows, keys to drop, rows to add).

    A player who leaves IN keeps their saved row as a VACANCY on their team
    — the sheet remembers the empty spot. Whoever is IN next and has no
    row (a /in, /sif, or waitlist promotion, however much later) fills a
    vacancy first, on the smallest team that has one, and that vacancy row
    goes. With no vacancy left, a newcomer joins the smallest team (lowest
    number on a tie). A player who comes back while their own row is still
    vacant simply returns to their team. In IN-list order throughout."""
    return _reconcile_rows(db.get_team_rows(rc_db_id(rc)), _players(rc), count)


def _reconcile_rows(saved: list[dict], players: list[tuple[str, str]],
                    count: int) -> tuple[list[dict], list[str], list[dict]]:
    """_reconcile on given rows — also used to preview a restore."""
    names = dict(players)
    keep = [dict(r, name=names[r["who_key"]]) for r in saved
            if r["who_key"] in names and 1 <= int(r["team_no"]) <= count]
    placed = {r["who_key"] for r in keep}
    vacant = [r for r in saved if r["who_key"] not in placed and 1 <= int(r["team_no"]) <= count]
    # Rows for a team that no longer exists can't be vacancies.
    stray = [r["who_key"] for r in saved
             if r["who_key"] not in placed and not 1 <= int(r["team_no"]) <= count]
    sizes = {n: 0 for n in range(1, count + 1)}
    for r in keep:
        sizes[int(r["team_no"])] += 1
    added, filled = [], []
    for key, name in players:
        if key in placed:
            continue
        open_teams = {int(r["team_no"]) for r in vacant}
        if open_teams:
            team = min(open_teams, key=lambda n: (sizes[n], n))
            slot = next(r for r in vacant if int(r["team_no"]) == team)
            vacant.remove(slot)
            filled.append(slot["who_key"])
        else:
            team = min(sizes, key=lambda n: (sizes[n], n))
        sizes[team] += 1
        added.append({"who_key": key, "name": name, "team_no": team})
    return keep + added, stray + filled, added


def view(rc, now: datetime | None = None) -> dict:
    """The teams for one open rollcall, read-only.

    {formed, count, locked, locked_by ('admin'|'game'|None), published_at,
     players_in, teams: [{no, label, emoji, players: [{key, name}]}]}"""
    meta = _meta(rc)
    count = meta["count"]
    locked, locked_by = _locked(rc, meta["lock_flag"], now)
    out = {
        "formed": count >= MIN_TEAMS,
        "count": count if count >= MIN_TEAMS else DEFAULT_TEAMS,
        "locked": locked,
        "locked_by": locked_by,
        "published_at": str(meta["published_at"]) if meta["published_at"] else None,
        "players_in": len(rc.inList),
        "teams": [],
        "versions_saved": 0,
    }
    if not out["formed"]:
        return out
    out["versions_saved"] = db.count_team_versions(rc_db_id(rc))
    rows, _drop, _added = _reconcile(rc, count)
    order = {key: i for i, (key, _n) in enumerate(_players(rc))}
    for n in range(1, count + 1):
        members = sorted((r for r in rows if int(r["team_no"]) == n),
                         key=lambda r: order.get(r["who_key"], 0))
        out["teams"].append({
            "no": n, "label": LABELS[n - 1], "emoji": EMOJI[n - 1],
            "players": [{"key": r["who_key"], "name": r["name"]} for r in members],
        })
    return out


def _sync(rc, count: int) -> list[dict]:
    """Save the reconciled sheet; returns its rows. Vacancy rows stay
    until someone fills them (see _reconcile)."""
    rows, drop, added = _reconcile(rc, count)
    rid = rc_db_id(rc)
    db.remove_team_players(rid, drop)
    for r in added:
        db.set_team_player(rid, r["who_key"], r["name"], r["team_no"], "auto")
    return rows


def _require_open(rc, now=None) -> dict:
    _require_enabled(rc)
    meta = _meta(rc)
    locked, locked_by = _locked(rc, meta["lock_flag"], now)
    if locked:
        why = "the game has started" if locked_by == "game" else "an admin locked them"
        raise incorrectParameter(f"Teams are locked ({why}). An admin can unlock them.")
    return meta


def _validate_count(count) -> int:
    try:
        count = int(count)
    except (TypeError, ValueError):
        raise incorrectParameter(f"Number of teams must be {MIN_TEAMS}–{MAX_TEAMS}.")
    if not MIN_TEAMS <= count <= MAX_TEAMS:
        raise incorrectParameter(f"Number of teams must be {MIN_TEAMS}–{MAX_TEAMS}.")
    return count


def log_change(rc, actor: str, actor_id: int, text: str) -> None:
    """One activity-log row per team change (never raises — log_admin_action
    swallows its own errors, and a lost log line must not cost the change)."""
    db.log_admin_action(rc.chat_id, int(actor_id or 0), actor, "teams",
                        rollcall_id=rc_db_id(rc), details=text)


def _split(rc, count: int, actor: str, rng) -> None:
    players = _players(rc)
    if len(players) < 2:
        raise incorrectParameter("Need at least 2 players IN to make teams.")
    players = list(players)
    rng.shuffle(players)
    rows = [{"who_key": key, "name": name, "team_no": i % count + 1}
            for i, (key, name) in enumerate(players)]
    db.replace_team_rows(rc_db_id(rc), rows, actor)
    db.update_rollcall(rc_db_id(rc), teams_count=count)


def form(rc, count, actor: str, *, actor_id: int, rng=random) -> dict:
    """Make teams (or re-make them with a different number of teams)."""
    count = _validate_count(count)
    _require_open(rc)
    _split(rc, count, actor, rng)
    from services import lineup
    lineup.autofill_new_teams(rc, actor)
    log_change(rc, actor, actor_id, f"made {count} teams")
    return view(rc)


def reshuffle(rc, actor: str, *, actor_id: int, rng=random) -> dict:
    meta = _require_open(rc)
    if meta["count"] < MIN_TEAMS:
        raise incorrectParameter("No teams yet — make teams first.")
    _split(rc, meta["count"], actor, rng)
    from services import lineup
    lineup.autofill_new_teams(rc, actor)
    log_change(rc, actor, actor_id, "reshuffled the teams")
    return view(rc)


def move(rc, key: str, team_no, actor: str, *, actor_id: int) -> dict:
    """Move one player to another team. team_no=None moves them to the next
    team round (what a Telegram tap does)."""
    meta = _require_open(rc)
    count = meta["count"]
    if count < MIN_TEAMS:
        raise incorrectParameter("No teams yet — make teams first.")
    rows = _sync(rc, count)
    row = next((r for r in rows if r["who_key"] == key), None)
    if row is None:
        raise incorrectParameter("That player isn't IN any more.")
    if team_no is None:
        team_no = int(row["team_no"]) % count + 1
    try:
        team_no = int(team_no)
    except (TypeError, ValueError):
        raise incorrectParameter("Unknown team.")
    if not 1 <= team_no <= count:
        raise incorrectParameter("Unknown team.")
    # Changing team drops their spot on the pitch: they're a sub on the new
    # team (services/lineup). Same team = nothing changes.
    db.set_team_players(rc_db_id(rc), [dict(
        {"who_key": key, "name": row["name"], "team_no": team_no},
        **({"position": None} if team_no != int(row["team_no"]) else {}))], actor)
    result = view(rc)
    result["moved"] = {"name": row["name"], "team": LABELS[team_no - 1]}
    if team_no != int(row["team_no"]):
        log_change(rc, actor, actor_id, f"moved {row['name']} to Team {LABELS[team_no - 1]}")
    return result


def swap(rc, key_a: str, key_b: str, actor: str, *, actor_id: int) -> dict:
    """Trade two players between their teams — the sizes stay as they are."""
    meta = _require_open(rc)
    if meta["count"] < MIN_TEAMS:
        raise incorrectParameter("No teams yet — make teams first.")
    rows = {r["who_key"]: r for r in _sync(rc, meta["count"])}
    a, b = rows.get(key_a), rows.get(key_b)
    if a is None or b is None:
        raise incorrectParameter("That player isn't IN any more.")
    if int(a["team_no"]) == int(b["team_no"]):
        raise incorrectParameter("Those two are on the same team.")
    # A swap trades their spots on the pitch too (services/lineup).
    db.set_team_players(rc_db_id(rc), [
        {"who_key": key_a, "name": a["name"], "team_no": int(b["team_no"]), "position": b.get("position")},
        {"who_key": key_b, "name": b["name"], "team_no": int(a["team_no"]), "position": a.get("position")},
    ], actor)
    result = view(rc)
    result["swapped"] = (a["name"], b["name"])
    log_change(rc, actor, actor_id, f"swapped {a['name']} and {b['name']}")
    return result


def check_editable(rc) -> None:
    """Raise unless teams can still be changed (on, formed and not locked)."""
    if _require_open(rc)["count"] < MIN_TEAMS:
        raise incorrectParameter("No teams yet — make teams first.")


def set_locked(rc, locked: bool, is_admin: bool, actor: str, *, actor_id: int) -> dict:
    _require_enabled(rc)
    if not is_admin:
        raise insufficientPermissions("Only an admin can lock or unlock teams.")
    meta = _meta(rc)
    if meta["count"] < MIN_TEAMS:
        raise incorrectParameter("No teams yet — make teams first.")
    if locked:
        _sync(rc, meta["count"])
    db.update_rollcall(rc_db_id(rc), teams_locked=_LOCKED if locked else _UNLOCKED)
    log_change(rc, actor, actor_id, "locked the teams" if locked else "unlocked the teams")
    return view(rc)


def _sheet_of(rc, v: dict) -> list[dict]:
    """The sheet as people see it (view), with each player's pitch spot."""
    spots = {r["who_key"]: r.get("position") for r in db.get_team_rows(rc_db_id(rc))}
    return [{"who_key": p["key"], "name": p["name"], "team_no": t["no"], "position": spots.get(p["key"])}
            for t in v["teams"] for p in t["players"]]


def changes(old: list[dict], new: list[dict], old_lineup=None, new_lineup=None) -> list[str]:
    """What changed between two sheets, in people's words: 'Ravi A → B',
    'Kiran joined B', 'Sam left A', 'Ravi moved on the pitch', 'Ravi BAT →
    BOWL', and 'formation' / 'players per side' / 'captains' / 'batting
    order' when the lineup settings differ (old_lineup/new_lineup: the
    rollcall's lineup JSON text, or None)."""
    before = {r["who_key"]: r for r in old}
    after = {r["who_key"]: r for r in new}
    out = []
    for r in new:
        was = before.get(r["who_key"])
        team = LABELS[int(r["team_no"]) - 1]
        if was is None:
            out.append(f"{r['name']} joined {team}")
        elif int(was["team_no"]) != int(r["team_no"]):
            out.append(f"{r['name']} {LABELS[int(was['team_no']) - 1]} → {team}")
        elif (was.get("position") or None) != (r.get("position") or None):
            a, b = was.get("position"), r.get("position")
            if ":" in str(a or "") or ":" in str(b or ""):
                out.append(f"{r['name']} moved on the pitch")
            else:
                out.append(f"{r['name']} {a or 'no role'} → {b or 'no role'}")
    out += [f"{r['name']} left {LABELS[int(r['team_no']) - 1]}"
            for r in old if r["who_key"] not in after and 1 <= int(r["team_no"]) <= MAX_TEAMS]
    if old_lineup is not None or new_lineup is not None:
        lo, ln = _lineup_dict(old_lineup), _lineup_dict(new_lineup)
        for key, words in (("formations", "formation"), ("side", "players per side"),
                           ("captains", "captains"), ("batting", "batting order")):
            if lo.get(key) != ln.get(key):
                out.append(words)
    return out


def _lineup_dict(raw) -> dict:
    import json
    try:
        v = json.loads(raw) if raw else {}
        return v if isinstance(v, dict) else {}
    except (TypeError, ValueError):
        return {}


def _changes_line(items: list[str], limit: int = 12) -> str:
    shown = ", ".join(items[:limit])
    return shown + (f" and {len(items) - limit} more" if len(items) > limit else "")


def publish(rc, is_admin: bool, actor: str, *, actor_id: int) -> tuple[dict, str]:
    """Record a publish and save it as the next version; returns (view,
    text to post to the group). v["published"] = {no, changes} — what changed
    since the previous version, for every surface's post."""
    _require_enabled(rc)
    if not is_admin:
        raise insufficientPermissions("Only an admin can publish teams.")
    meta = _meta(rc)
    if meta["count"] < MIN_TEAMS:
        raise incorrectParameter("No teams yet — make teams first.")
    _sync(rc, meta["count"])
    rid = rc_db_id(rc)
    db.update_rollcall(rid, teams_published_at=datetime.now(timezone.utc).replace(tzinfo=None))
    v = view(rc)
    sheet = _sheet_of(rc, v)
    lineup_now = (db.get_rollcall(rid) or {}).get("lineup")
    previous = db.list_team_versions(rid)
    no = db.add_team_version(rid, meta["count"], sheet, lineup_now, actor, int(actor_id or 0))
    diff = changes(previous[0]["sheet"], sheet, previous[0].get("lineup"), lineup_now) if previous else []
    v["published"] = {"no": no, "changes": diff, "first": not previous}
    log_change(rc, actor, actor_id, f"published the teams (v{no})")
    return v, render_text(rc, v) + published_note(v)


def published_note(v: dict) -> str:
    """The line under a published sheet: its version, and what changed."""
    pub = v.get("published") or {}
    if not pub:
        return ""
    if pub.get("first"):
        return f"\n\n📌 Version {pub['no']}"
    if not pub.get("changes"):
        return f"\n\n📌 Version {pub['no']} — no changes since the last one"
    return f"\n\n📌 Version {pub['no']} — changes: {_changes_line(pub['changes'])}"


def _restored_sheet(rc, saved: dict) -> list[dict]:
    """What restore(saved) would leave on the sheet, without writing: the
    saved rows reconciled with today's IN list (someone gone leaves an empty
    spot, someone new fills one) — so the preview says what really happens."""
    count = int(saved["teams_count"])
    rows, _drop, _added = _reconcile_rows(saved["sheet"], _players(rc), count)
    spots = {r["who_key"]: r.get("position") for r in saved["sheet"]}
    return [{"who_key": r["who_key"], "name": r["name"], "team_no": int(r["team_no"]),
             "position": spots.get(r["who_key"])} for r in rows]


def versions(rc, v: dict | None = None) -> list[dict]:
    """Saved versions, newest first, for a picker: [{no, by, at (ISO), ago,
    teams, sizes ('6 · 6'), changes}] — changes = what restoring it would do
    to the sheet now (team, pitch spot, role, formation, captains…); empty
    means it is the same as now. v: the view already built, if any."""
    v = v if v is not None else view(rc)
    now = _sheet_of(rc, v) if v["formed"] else []
    lineup_now = (db.get_rollcall(rc_db_id(rc)) or {}).get("lineup")
    out = []
    for r in db.list_team_versions(rc_db_id(rc)):
        after = _restored_sheet(rc, r)
        sizes = [sum(1 for p in after if int(p["team_no"]) == n) for n in range(1, int(r["teams_count"]) + 1)]
        at = r.get("published_at")
        out.append({"no": int(r["version_no"]), "by": r.get("published_by") or "an admin",
                    "at": at.isoformat() if hasattr(at, "isoformat") else (str(at) if at else None),
                    "ago": ago(at),
                    "teams": int(r["teams_count"]), "sizes": " · ".join(str(n) for n in sizes),
                    "changes": changes(now, after, lineup_now, r.get("lineup"))})
    return out


CHANGES_SHOWN = 5


def recent_changes(rc, limit: int = CHANGES_SHOWN) -> list[dict]:
    """The game's last team changes, newest first, for the 🕘 Versions view
    on both surfaces: [{by, text, at (ISO), ago}] — "Ravi moved Amit to
    Team B · 3 min ago". From the team log (log_change); single drags and
    batting-order taps aren't logged, so they don't show."""
    try:
        rows = db.get_team_changes(rc_db_id(rc), limit)
    except Exception:
        logging.exception("team changes: read failed")
        return []
    out = []
    for r in rows:
        at = r.get("created_at")
        out.append({"by": (r.get("admin_name") or "someone")[:40],
                    "text": (r.get("details") or "")[:80],
                    "at": at.isoformat() if hasattr(at, "isoformat") else (str(at) if at else None),
                    "ago": ago(at)})
    return out


def ago(at, now: datetime | None = None) -> str:
    """'just now', '12 min ago', '3 h ago', '2 d ago' for a stored (UTC) time."""
    if not at:
        return ""
    if not isinstance(at, datetime):
        try:
            at = datetime.fromisoformat(str(at).replace("Z", "+00:00").replace(" ", "T"))
        except ValueError:
            return ""
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    mins = int(((now or datetime.now(timezone.utc)) - at).total_seconds() // 60)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    if mins < 48 * 60:
        return f"{mins // 60} h ago"
    return f"{mins // 1440} d ago"


def restore(rc, version_no, actor: str, *, actor_id: int) -> dict:
    """Put a saved version back — anyone who may edit, while unlocked.
    Players who left IN since then keep an empty spot (the usual vacancy)
    and anyone IN since fills it, as after any change. v["restored"] = no."""
    _require_open(rc)
    try:
        version_no = int(version_no)
    except (TypeError, ValueError):
        raise incorrectParameter("Unknown version.")
    saved = next((r for r in db.list_team_versions(rc_db_id(rc)) if int(r["version_no"]) == version_no), None)
    if saved is None:
        raise incorrectParameter("That version isn't saved any more.")
    db.restore_team_sheet(rc_db_id(rc), int(saved["teams_count"]), saved["sheet"], saved.get("lineup"), actor)
    _sync(rc, int(saved["teams_count"]))
    log_change(rc, actor, actor_id, f"restored the teams to v{version_no}")
    result = view(rc)
    result["restored"] = version_no
    return result


def clear_versions(rc, is_admin: bool, actor: str, *, actor_id: int) -> int:
    """Delete every saved version of this game (admins). Returns how many."""
    _require_enabled(rc)
    if not is_admin:
        raise insufficientPermissions("Only an admin can clear saved versions.")
    n = db.clear_team_versions(rc_db_id(rc))
    if n:
        log_change(rc, actor, actor_id, f"cleared {n} saved version(s)")
    return n


def summary_section(rc) -> str | None:
    """The end-of-game summary's team section, replacing its IN list — or
    None when this game had no teams (the summary then lists IN as usual).
    Read before the rollcall closes, so the sheet still matches its IN list."""
    try:
        if not enabled(rc.chat_id):
            return None
        v = view(rc)
    except Exception:
        logging.exception("teams summary failed for rollcall %s", rc_db_id(rc))
        return None
    if not v["formed"]:
        return None
    lines = ["Teams:"]
    for team in v["teams"]:
        lines.append(f"{team['emoji']} Team {team['label']} · {players(len(team['players']))}")
        lines.extend(f"{i}. {p['name']}" for i, p in enumerate(team["players"], 1))
        if not team["players"]:
            lines.append("Nobody")
        lines.append("")
    return "\n".join(lines) + "\n"


def player_by_token(v: dict, token: str) -> str | None:
    """The sheet key a Telegram button token stands for. Members ride as
    their key; guests as 'g' + callback_key(key), re-checked against the
    current sheet so a stale or forged token can't pick anyone else."""
    from utils.text import callback_key
    for team in v["teams"]:
        for p in team["players"]:
            if token == p["key"] or token == "g" + callback_key(p["key"]):
                return p["key"]
    return None


def button_token(key: str) -> str:
    from utils.text import callback_key
    return key if key.startswith("u") else "g" + callback_key(key)


def game_details(rc) -> list[tuple[str, str]]:
    """The game's details (services.common.rollcall_details — the one list)."""
    from services.common import rollcall_details
    return rollcall_details(rc)


def details_text(rc) -> str:
    """The details as lines for a Telegram message or caption."""
    return "\n".join(f"{e} {t}" for e, t in game_details(rc))




def players(n: int) -> str:
    """'8 players' — every team heading says how many, so nobody counts by hand."""
    return f"{n} player{'' if n == 1 else 's'}"


def heading(rc, label: str) -> list[str]:
    """A team sheet's first lines: '⚽ Teams — Title (ID: n)' and the game's
    details (services.common.rollcall_details) — on every sheet, picker,
    publish, /lineup and Copy text alike."""
    from services.common import rollcall_details_text, rollcall_number
    title = rc.title if rc.title and rc.title != "<Empty>" else "this game"
    n = rollcall_number(rc)
    return [f"{label} — {title}" + (f" (ID: {n})" if n else ""), rollcall_details_text(rc)]


def render_text(rc, v: dict) -> str:
    if not v["formed"]:
        return "\n".join(heading(rc, "⚽ Teams")) + "\n\nNo teams yet."   # the heading already says how many are IN
    lines = heading(rc, "⚽ Teams")
    for team in v["teams"]:
        lines.append("")
        lines.append(f"{team['emoji']} Team {team['label']} · {players(len(team['players']))}")
        lines.extend(f"{i}. {p['name']}" for i, p in enumerate(team["players"], 1)) if team["players"] \
            else lines.append("—")
    if v["locked"]:
        lines.append("")
        lines.append("🔒 Locked" + (" — game time reached" if v["locked_by"] == "game" else ""))
    return "\n".join(lines)
