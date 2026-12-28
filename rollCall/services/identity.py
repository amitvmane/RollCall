"""
Identity-merge services — platform-agnostic core for combining a real
Telegram user with one or more free-text proxy aliases (or several proxy
aliases with each other) so stats/dues/ghost-tracking treat them as one
person.

Problem this solves: an admin repeatedly uses /sif to add the same
physically-present regulars by free-text name instead of having them vote
themselves via /in — fragmenting one real person's attendance/streaks/
ghost-count/dues history across a proxy-name identity, sometimes several
differently-spelled ones (nicknames, surnames, typos).

Design: an alias/link table (`identity_links`) resolved at READ time.
Historical rows in dues_entries, ghost_records, user_stats, proxy_stats,
proxy_users etc. are NEVER mutated — dues_entries is explicitly append-only
per CLAUDE.md, and this also makes unmerge trivial (delete the link row,
everything reverts since nothing was ever rewritten). The one deliberate
exception: services/dues.py's _resolve_member canonicalizes a resolved
name before returning, so future dues commands typed against an old alias
spelling attribute to the merged identity instead of forking the ledger
again — see that module for the reasoning.

Only the alias side of a link is ever a proxy name — real user_ids are
always canonical/self (never merged "into" something else). Chains are
flattened at write time (merging into an already-aliased name targets ITS
final canonical) and cascaded (any alias that was targeting the thing just
merged gets re-pointed too), so every read site needs exactly one lookup,
never a recursive walk.

Writes elsewhere (voting, ghost-increment) are NOT merge-aware — a vote or
a ghost-mark always lands on whichever identity actually did it. Only
reads/aggregation (this module, plus the db.py functions it wraps) combine
across an alias group.
"""
from __future__ import annotations

import re
from typing import Optional

import db
from exceptions import incorrectParameter, parameterMissing
from rollcall_manager import manager
from services import guest_ids

_MAX_ALIAS_LEN = 40  # matches services/proxy.py's _MAX_PROXY_NAME_LEN
_SUGGEST_THRESHOLD = 2  # tighter than services/ghost.py's find_ghost_record's 3 —
                         # suggestions run unattended over many pairs, so a lower
                         # bar avoids noisy false positives; ghost.py's 3 is a
                         # single deliberate user-typed lookup, different
                         # precision/recall tradeoff


def _norm(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise parameterMissing("A name is required.")
    if len(name) > _MAX_ALIAS_LEN:
        raise parameterMissing(f"Name is too long (max {_MAX_ALIAS_LEN} characters).")
    return name


def _normalize_for_match(name: str) -> str:
    """Strip whitespace/punctuation noise and lowercase before fuzzy-
    comparing two names, so "Amit K" vs "AmitK" (or "Amit-K") counts as
    identical rather than the raw Levenshtein distance penalizing the
    formatting difference as if it were a real spelling difference."""
    return re.sub(r"[\s.\-_]+", "", (name or "").lower())


def _pct(num: int, denom: int) -> Optional[float]:
    return round(num / denom * 100, 1) if denom > 0 else None


def _display_name_for_user(chat_id: int, user_id: int) -> str:
    info = db.get_member_display_info(chat_id, user_id)
    if info:
        return info.get("first_name") or info.get("username") or str(user_id)
    return str(user_id)


def resolve_canonical(chat_id: int, *, user_id: Optional[int] = None,
                       proxy_name: Optional[str] = None) -> dict:
    """Single-hop resolution of one identity to its canonical form.

    Pass exactly one of user_id/proxy_name. Real users are always already
    canonical (the alias side of a link is always a proxy name). A proxy
    name with no active link resolves to itself.

    Returns: {"kind": "user"|"proxy", "user_id": int|None, "proxy_name": str|None}
    """
    if user_id is not None:
        return {"kind": "user", "user_id": user_id, "proxy_name": None}
    link = db.get_identity_link(chat_id, proxy_name)
    if link is None:
        return {"kind": "proxy", "user_id": None, "proxy_name": proxy_name}
    if link["canonical_user_id"] is not None:
        return {"kind": "user", "user_id": link["canonical_user_id"], "proxy_name": None}
    return {"kind": "proxy", "user_id": None, "proxy_name": link["canonical_proxy_name"]}


def get_canonical_map(chat_id: int) -> dict[str, dict]:
    """Batch version of resolve_canonical for proxy names — one query
    (list_identity_links) instead of one get_identity_link call per row.
    Built for hot aggregators (get_ghost_leaderboard,
    get_leaderboard_by_attendance, get_all_dues_balances) that used to call
    resolve_canonical once per proxy row — each such call hit the DB, so a
    chat with a long ghost/proxy history turned one leaderboard render into
    1 query + N. Real users never need this (resolve_canonical is already
    O(1) in-memory for them via its early return), so this only replaces
    the proxy-row DB hit.

    Returns {lower(alias_proxy_name): canonical_dict} for every currently-
    linked alias in the chat. A name absent from this map isn't linked —
    callers should fall back to treating it as its own canonical, matching
    resolve_canonical's own behavior when get_identity_link finds nothing:
    canonical_map.get(name.lower(), {"kind": "proxy", "user_id": None, "proxy_name": name})
    """
    links = db.list_identity_links(chat_id, status="linked")
    result: dict[str, dict] = {}
    for link in links:
        canonical = (
            {"kind": "user", "user_id": link["canonical_user_id"], "proxy_name": None}
            if link["canonical_user_id"] is not None
            else {"kind": "proxy", "user_id": None, "proxy_name": link["canonical_proxy_name"]}
        )
        result[link["alias_proxy_name"].lower()] = canonical
    return result


def proxy_member_resolver(chat_id: int, members: Optional[list] = None):
    """fn(proxy_name) -> the current member a proxy name stands for, or None.

    The one rule for "this /sif name IS that member" — used by /buzz (skip
    them, they're on the list) and by proxy votes (their vote answers their
    buzzes). A name is a member when:
      * it is merged into that member (identity_links, canonical user), or
      * it is "@username" of a current member (usernames are unique), or
      * it is merged with other names (either side of the merge) and exactly
        one name in that group is "@username" of a current member.
    Plain names never match a member by spelling alone — two people called
    "Rahul" stay two people until an admin merges them. Two different
    @usernames in one group → no match (ambiguous, so nobody is skipped).

    Built once (two queries), then each lookup is in memory.
    """
    canonical_map = get_canonical_map(chat_id)
    if members is None:
        members = db.get_active_members(chat_id)
    by_username: dict[str, int] = {}
    for m in members or []:
        un = (m.get("username") or "").strip().lstrip("@").lower()
        uid = m.get("user_id")
        if un and isinstance(uid, int) and not isinstance(uid, bool):
            by_username[un] = uid
    groups: dict[str, set] = {}   # lower(canonical proxy) -> lower(aliases)
    for alias, canon in canonical_map.items():
        if canon["kind"] == "proxy" and canon["proxy_name"]:
            groups.setdefault(canon["proxy_name"].lower(), set()).add(alias)

    def _username_hit(name: str) -> Optional[int]:
        name = name.strip()
        return by_username.get(name[1:].lower()) if name.startswith("@") and len(name) > 1 else None

    def resolve(proxy_name) -> Optional[int]:
        key = str(proxy_name or "").strip().lower()
        if not key:
            return None
        canon = canonical_map.get(key)
        if canon and canon["kind"] == "user":
            return canon["user_id"]
        direct = _username_hit(key)
        if direct is not None:
            return direct
        head = canon["proxy_name"].lower() if canon else key
        hits = {h for h in (_username_hit(n) for n in {head} | groups.get(head, set())) if h is not None}
        return hits.pop() if len(hits) == 1 else None

    return resolve


def get_alias_group(chat_id: int, *, user_id: Optional[int] = None,
                     proxy_name: Optional[str] = None) -> dict:
    """Resolve to canonical, then collect every alias pointing at it.

    Returns:
      {"kind": "user"|"proxy", "user_id": int|None, "proxy_name": str|None,
       "aliases": list[str], "display_name": str}
    """
    canonical = resolve_canonical(chat_id, user_id=user_id, proxy_name=proxy_name)
    links = db.get_links_by_canonical(
        chat_id,
        canonical_user_id=canonical["user_id"],
        canonical_proxy_name=canonical["proxy_name"],
    )
    display_name = (_display_name_for_user(chat_id, canonical["user_id"])
                     if canonical["kind"] == "user" else canonical["proxy_name"])
    return {**canonical, "aliases": sorted(l["alias_proxy_name"] for l in links),
            "display_name": display_name}


def list_identity_groups(chat_id: int) -> list[dict]:
    """Every merge group currently active in a chat (canonical identities
    that have >=1 alias), with a resolved display_name for the canonical.

    Derived by resolving every known proxy name individually rather than
    reading identity_links rows directly: the alias-side uniqueness is
    case-insensitive (matches how every lookup in this module resolves
    names), so two case/whitespace variants of the same raw string (e.g.
    "amit" and "Amit") collapse onto a single link row — the OTHER variant
    still resolves correctly via case-insensitive lookup but has no row of
    its own, so reading rows directly would silently omit it from its
    group's alias list. Re-deriving per name keeps this complete."""
    discarded_lower = {n.lower() for n in list_discarded(chat_id)}
    groups: dict[tuple, dict] = {}
    links = get_canonical_map(chat_id)
    for name in db.get_all_proxy_names(chat_id):
        if name.lower() in discarded_lower:
            continue
        canonical = links.get(name.lower()) or {"kind": "proxy", "user_id": None, "proxy_name": name}
        # Deliberately an EXACT (case-sensitive) comparison, not .lower():
        # the alias lookup itself is case-insensitive, so once "amit" is
        # linked to canonical "Amit", resolving EITHER "Amit" or "amit"
        # finds the very same row. Comparing lowercased strings can't tell
        # "the canonical querying its own name" apart from "the alias
        # querying via that same case-insensitive lookup" — they'd both
        # say "amit"=="amit". Only an exact-string match confirms this
        # query's raw spelling IS the literal stored canonical.
        is_self = canonical["kind"] == "proxy" and canonical["proxy_name"] == name
        if is_self:
            continue  # canonical identities aren't their own alias
        if canonical["kind"] == "user":
            key = ("user", canonical["user_id"])
        else:
            key = ("proxy", (canonical["proxy_name"] or "").lower())
        entry = groups.setdefault(key, {"canonical": canonical, "aliases": []})
        entry["aliases"].append(name)

    result = []
    for (kind, ident), data in groups.items():
        aliases = data["aliases"]
        if kind == "user":
            result.append({
                "kind": "user", "user_id": ident, "proxy_name": None,
                "aliases": sorted(aliases),
                "display_name": _display_name_for_user(chat_id, ident),
            })
        else:
            proxy_name = data["canonical"]["proxy_name"] or ident
            result.append({
                "kind": "proxy", "user_id": None, "proxy_name": proxy_name,
                "aliases": sorted(aliases), "display_name": proxy_name,
            })
    result.sort(key=lambda g: (g["display_name"] or "").lower())
    return result


@guest_ids.followed
def link_identities(chat_id: int, alias_proxy_name: str, *,
                     canonical_user_id: Optional[int] = None,
                     canonical_proxy_name: Optional[str] = None,
                     admin_user_id: int, admin_name: str) -> dict:
    """Merge alias_proxy_name into the given canonical identity (pass
    exactly one of canonical_user_id/canonical_proxy_name).

    Flattens: if canonical_proxy_name is itself currently an alias of
    something else, the new link is written against THAT final target.
    Cascades: any OTHER existing aliases that were pointing at
    alias_proxy_name get re-pointed to the same final target in the same
    call, so no alias is ever more than one hop from canonical.

    Returns the resulting get_alias_group() for the canonical identity.
    Raises: parameterMissing (bad args), incorrectParameter (self-merge, cycle).
    """
    alias_proxy_name = _norm(alias_proxy_name)
    if (canonical_user_id is None) == (canonical_proxy_name is None):
        raise parameterMissing("Specify exactly one merge target: a real user or another proxy name.")

    if canonical_user_id is not None and not db.is_active_chat_member(chat_id, canonical_user_id):
        # canonical_user_id is caller-supplied and otherwise unchecked — a
        # typo or a bad-faith merge could permanently combine a proxy's
        # dues/attendance history onto an arbitrary Telegram user id who
        # has never even been in this chat (or who left long ago). Require
        # the target to be a currently-active member (chat_members,
        # is_active) before the merge can proceed.
        raise incorrectParameter("That user isn't a known member of this group.")

    if canonical_proxy_name is not None:
        canonical_proxy_name = _norm(canonical_proxy_name)
        if canonical_proxy_name.lower() == alias_proxy_name.lower():
            raise incorrectParameter("Can't merge a name into itself.")
        target = resolve_canonical(chat_id, proxy_name=canonical_proxy_name)
        final_user_id = target["user_id"] if target["kind"] == "user" else None
        final_proxy_name = target["proxy_name"] if target["kind"] == "proxy" else None
    else:
        final_user_id = canonical_user_id
        final_proxy_name = None

    if final_proxy_name is not None and final_proxy_name.lower() == alias_proxy_name.lower():
        raise incorrectParameter("This merge would create a cycle.")

    # Cascade: alias_proxy_name may itself have had aliases pointing at it
    # (it was a merge target before) — repoint them to the new final target
    # so nothing is ever more than one hop from canonical. Both writes share
    # one transaction (merge_identity_link) so a crash between them can't
    # leave a stale multi-hop chain.
    db.merge_identity_link(
        chat_id, alias_proxy_name,
        canonical_user_id=final_user_id, canonical_proxy_name=final_proxy_name,
        created_by=admin_user_id, created_by_name=admin_name,
    )

    # If this name had been signed off as a standalone person, that's now
    # contradicted — it turned out to be an alias after all. Drop the marker
    # so it can't linger and re-offer the name as its own identity.
    db.undiscard_identity_name(chat_id, alias_proxy_name, status="standalone")

    db.log_admin_action(
        chat_id, admin_user_id, admin_name, "identity_merge",
        target_name=alias_proxy_name,
        details=(f"user:{final_user_id}" if final_user_id is not None else f"proxy:{final_proxy_name}"),
    )
    return get_alias_group(chat_id, user_id=final_user_id, proxy_name=final_proxy_name)


@guest_ids.followed
def unmerge_identity(chat_id: int, alias_proxy_name: str, *,
                      admin_user_id: int, admin_name: str) -> dict:
    """Delete this alias's own link row. Sibling aliases in the same group
    are untouched (chain-flattening means no alias points at another
    alias, only ever at the shared final canonical). Idempotent — a no-op
    if the alias wasn't linked."""
    alias_proxy_name = _norm(alias_proxy_name)
    deleted = db.delete_identity_link(chat_id, alias_proxy_name)
    if deleted:
        db.log_admin_action(chat_id, admin_user_id, admin_name, "identity_unmerge",
                             target_name=alias_proxy_name)
    return {"unmerged": deleted}


def _auto_merge_exact_duplicates(chat_id: int) -> None:
    """Silently auto-merge proxy names that are identical except for case/
    whitespace (e.g. "Amit" / "amit" / " Amit "  / "Amit  K" vs "Amit K")
    — these are certainly the same physical person typed slightly
    differently, unlike the fuzzy Levenshtein suggestions which genuinely
    need human review. Deliberately proxy<->proxy ONLY: a proxy name that
    exactly matches a REAL member's name is NOT auto-merged (common first
    names could coincidentally collide — that case still needs a human to
    confirm via the suggestion list).

    Runs as a cheap idempotent pre-pass every time identities/suggestions
    are listed (once merged, the alias is filtered out of future passes).
    Uses a system actor (admin_user_id=0) in the audit log, matching the
    scheduler's "ended_by_user_id=0" sentinel convention for non-human-
    initiated actions.

    Deliberately calls db.upsert_identity_link directly rather than going
    through link_identities: that function's self-merge guard is (by
    design, and tested) case-insensitive — appropriate for a human-typed
    manual merge, where "amit" vs "Amit" being treated as identical is
    exactly what should block a confusing manual pick. Here it's the
    opposite: we've already independently verified the two raw strings are
    genuinely different (case/whitespace) with no existing link, so a
    direct upsert is correct and avoids that guard rejecting the exact
    case this function exists to handle. No chain-flattening/cascade is
    needed either — both variants are confirmed unlinked, so there's
    nothing to flatten."""
    proxy_names = db.get_all_proxy_names(chat_id)
    linked_lower = {l["alias_proxy_name"].lower() for l in db.list_identity_links(chat_id, status="linked")}
    discarded_lower = {n.lower() for n in list_discarded(chat_id)}
    standalone_lower = {n.lower() for n in list_standalone(chat_id)}
    groups: dict[str, list[str]] = {}
    for name in proxy_names:
        if name.lower() in linked_lower or name.lower() in discarded_lower:
            continue
        key = " ".join(name.split()).lower()
        groups.setdefault(key, []).append(name)
    groups = {k: v for k, v in groups.items() if len(v) > 1}
    if not groups:
        return
    _link_variants(chat_id, groups, standalone_lower)


@guest_ids.followed
def _link_variants(chat_id: int, groups: dict, standalone_lower: set) -> None:
    for variants in groups.values():
        variants = sorted(variants)  # deterministic canonical pick
        # A standalone variant is an admin-confirmed real person, so it wins
        # the canonical slot outright rather than letting sort order decide —
        # otherwise a later " rohit " typo could capture the canonical slot
        # from the "Rohit" the admin already signed off on. The other
        # variants still fold in as aliases: every name in this group is the
        # same string modulo case/whitespace, so they're the same person by
        # this function's own premise, standalone verdict or not.
        standalone_variants = [v for v in variants if v.lower() in standalone_lower]
        canonical = standalone_variants[0] if standalone_variants else variants[0]
        aliases = [v for v in variants if v != canonical]
        for alias in aliases:
            db.upsert_identity_link(chat_id, alias, canonical_proxy_name=canonical,
                                     created_by=0, created_by_name="System (auto)")
            db.log_admin_action(chat_id, 0, "System (auto)", "identity_merge",
                                 target_name=alias,
                                 details=f"proxy:{canonical} (auto, exact duplicate)")


def list_all_identities(chat_id: int) -> list[dict]:
    """Every mergeable identity in the chat for the picker UI: active real
    members + every distinct proxy name ever used (excluding discarded
    ones), each tagged with its current resolution (so the UI can show
    "Ajya -> merged into Ajay" inline instead of listing an already-merged
    alias as free-standing). Sorted alphabetically by display_name.

    Standalone names (real people with no Telegram account) ARE included,
    flagged `standalone: True` — that flag is what keeps them out of the
    review queue in the UI while leaving them selectable as merge targets.
    Discarded names are the ones dropped outright."""
    _auto_merge_exact_duplicates(chat_id)
    discarded_lower = {n.lower() for n in list_discarded(chat_id)}
    standalone_lower = {n.lower() for n in list_standalone(chat_id)}
    activity = db.get_proxy_name_activity(chat_id)  # {name: {"count", "last_seen"}}, one grouped query
    result = []
    own_names = db.get_renamed_members(chat_id)
    for m in db.get_active_members(chat_id):
        result.append({
            "account_name": own_names.get(m["user_id"], (None, None))[1],   # set = renamed by an admin
            "kind": "user", "user_id": m["user_id"], "proxy_name": None,
            "display_name": m.get("first_name") or m.get("username") or str(m["user_id"]),
            "merged_into": None,  # real users are always canonical, never an alias
            "proxy_count": None, "proxy_last_seen": None,  # only meaningful for proxy names
            "standalone": False,  # only meaningful for proxy names
        })
    links = get_canonical_map(chat_id)
    names = list(db.get_all_proxy_names(chat_id))
    # A renamed guest's new name leads their history but may not have played
    # under it yet: still a person to show, merge into and suggest.
    names += sorted({c["proxy_name"] for c in links.values() if c["kind"] == "proxy"} - set(names))
    for name in names:
        if name.lower() in discarded_lower:
            continue
        canonical = links.get(name.lower()) or {"kind": "proxy", "user_id": None, "proxy_name": name}
        # Deliberately an EXACT (case-sensitive) comparison, not .lower():
        # the alias lookup itself is case-insensitive, so once "amit" is
        # linked to canonical "Amit", resolving EITHER "Amit" or "amit"
        # finds the very same row. Comparing lowercased strings can't tell
        # "the canonical querying its own name" apart from "the alias
        # querying via that same case-insensitive lookup" — they'd both
        # say "amit"=="amit". Only an exact-string match confirms this
        # query's raw spelling IS the literal stored canonical.
        is_self = canonical["kind"] == "proxy" and canonical["proxy_name"] == name
        act = activity.get(name, {})
        result.append({
            "kind": "proxy", "user_id": None, "proxy_name": name,
            "display_name": name,
            "merged_into": None if is_self else canonical,
            "proxy_count": act.get("count"), "proxy_last_seen": act.get("last_seen"),
            "standalone": name.lower() in standalone_lower,
        })
    result.sort(key=lambda i: (i["display_name"] or "").lower())
    return result


def guest_names(chat_id: int, limit: int = 200) -> list[dict]:
    """Names an admin has added before (proxy / /sif people), for the web
    "Add someone" box to suggest — so picking "Ravi" reuses that person
    instead of a typo starting a new one the merge queue must clean up.

    Built from list_all_identities, so it agrees with the merge panel:
    discarded names are left out, an alias merged into another guest is
    counted under that guest's name, and an alias merged into a Telegram
    member is left out (that person votes as themselves). Most recently
    seen first: [{"name", "count", "last_seen"}]."""
    out: dict[str, dict] = {}
    for i in list_all_identities(chat_id):
        if i["kind"] != "proxy":
            continue
        into = i["merged_into"]
        if into is not None and into.get("kind") != "proxy":
            continue
        name = into["proxy_name"] if into is not None else i["proxy_name"]
        row = out.setdefault(name.lower(), {"name": name, "count": 0, "last_seen": None})
        if into is None:
            row["name"] = name   # the canonical's own spelling wins
        row["count"] += i["proxy_count"] or 0
        seen = i["proxy_last_seen"]
        if seen and (row["last_seen"] is None or seen > row["last_seen"]):
            row["last_seen"] = seen
    rows = sorted(out.values(), key=lambda r: (r["last_seen"] or "", r["count"]), reverse=True)
    return rows[:limit]


def list_discarded(chat_id: int) -> list[str]:
    """Every proxy name marked invalid/garbage in this chat (hidden from
    suggestions/picker/identities list, but reversible — see
    discard_identity)."""
    return sorted(l["alias_proxy_name"] for l in db.list_identity_links(chat_id, status="discarded"))


def list_standalone(chat_id: int) -> list[str]:
    """Every proxy name confirmed as a real person with no Telegram account
    (see mark_standalone). Unlike discarded names these stay visible and
    stay valid merge targets — they're just done being reviewed."""
    return sorted(l["alias_proxy_name"] for l in db.list_identity_links(chat_id, status="standalone"))


def mark_standalone(chat_id: int, alias_proxy_name: str, *,
                     admin_user_id: int, admin_name: str) -> dict:
    """Confirm a proxy name is a REAL one-off person (a guest with no
    Telegram account), not a duplicate of anyone. Removes it from the
    review queue permanently — the admin has answered "there is nothing to
    merge here" — while keeping it a first-class canonical identity: it
    still appears in the identities list and is still offered as a merge
    target, so if a near-identical name shows up months later it folds into
    this one instead of starting a fresh unmatched name.

    This is the non-destructive counterpart to discard_identity, which is
    for garbage strings. Reversible via unmark_standalone."""
    alias_proxy_name = _norm(alias_proxy_name)
    # Mutually exclusive with 'discarded' — see discard_identity.
    db.undiscard_identity_name(chat_id, alias_proxy_name, status="discarded")
    db.discard_identity_name(chat_id, alias_proxy_name,
                              created_by=admin_user_id, created_by_name=admin_name,
                              status="standalone")
    db.log_admin_action(chat_id, admin_user_id, admin_name, "identity_standalone",
                         target_name=alias_proxy_name)
    return {"standalone": True}


def unmark_standalone(chat_id: int, alias_proxy_name: str, *,
                       admin_user_id: int, admin_name: str) -> dict:
    """Reverse mark_standalone — puts the name back in the review queue.
    Idempotent: a no-op if it wasn't marked standalone."""
    alias_proxy_name = _norm(alias_proxy_name)
    restored = db.undiscard_identity_name(chat_id, alias_proxy_name, status="standalone")
    if restored:
        db.log_admin_action(chat_id, admin_user_id, admin_name, "identity_unstandalone",
                             target_name=alias_proxy_name)
    return {"restored": restored}


def discard_identity(chat_id: int, alias_proxy_name: str, *,
                      admin_user_id: int, admin_name: str) -> dict:
    """Mark a garbage/invalid proxy name (a stray "2", "]", or other typo
    from /sif) so it stops appearing in suggestions, the merge picker, and
    the identities list. Nothing is deleted — its historical proxy_users
    rows are untouched — so this is always reversible via undiscard_identity."""
    alias_proxy_name = _norm(alias_proxy_name)
    # 'discarded' and 'standalone' are mutually exclusive verdicts on the
    # same name — clear the other one so a reversal can't resurrect a stale
    # second row and leave the name in both buckets at once.
    db.undiscard_identity_name(chat_id, alias_proxy_name, status="standalone")
    db.discard_identity_name(chat_id, alias_proxy_name,
                              created_by=admin_user_id, created_by_name=admin_name)
    db.log_admin_action(chat_id, admin_user_id, admin_name, "identity_discard",
                         target_name=alias_proxy_name)
    return {"discarded": True}


def undiscard_identity(chat_id: int, alias_proxy_name: str, *,
                        admin_user_id: int, admin_name: str) -> dict:
    """Reverse discard_identity. Idempotent — a no-op if it wasn't discarded."""
    alias_proxy_name = _norm(alias_proxy_name)
    restored = db.undiscard_identity_name(chat_id, alias_proxy_name)
    if restored:
        db.log_admin_action(chat_id, admin_user_id, admin_name, "identity_undiscard",
                             target_name=alias_proxy_name)
    return {"restored": restored}


def list_suggestions(chat_id: int, limit: int = 200) -> list[dict]:
    """Fuzzy "possible duplicates" — proxy names vs each other AND vs
    active real members' first_name/username. Reuses services/ghost.py's
    lazy-import Levenshtein pattern. Never real<->real. Excludes aliases
    already linked, discarded, or (alias, candidate) pairs already
    dismissed.

    Names are normalized (whitespace/punctuation stripped) before
    comparing, and each proxy name contributes at most ONE suggestion
    (its single best-scoring match) — every candidate within threshold
    for every name produced an unbounded, noisy list; capping per-name
    keeps this to roughly one row per unmatched name, best-first.

    Each result also carries a `confidence` label so callers (the merge
    panel) can visually distinguish a near-certain match from a genuine
    guess: "exact_username"/"exact_first_name" (normalized score 0
    against a real member's username/first_name — username wins ties
    since it's the stronger identity signal, first names commonly
    collide across different people), "exact_proxy" (normalized score 0
    against another proxy name — note _auto_merge_exact_duplicates
    already silently merges away same-chat exact proxy duplicates before
    this runs, so this label is reachable but rare here), or "close"
    (a real but non-zero edit distance, i.e. a genuine guess).

    limit defaults high (200, not the old 20) — the O(n^2) comparison
    below already scores every pair before this function slices to
    limit, so raising it costs nothing extra and avoids a visible row in
    a large chat silently missing its suggestion badge just because 20
    other names elsewhere happened to score better.

    Returns [] (no Levenshtein) if the optional dependency isn't installed
    — same graceful degrade as find_ghost_record."""
    try:
        from Levenshtein import distance as lev_distance
    except ImportError:
        return []

    _auto_merge_exact_duplicates(chat_id)
    from services.rename import is_stand_in
    # "+1" is someone else each game: merging it gives all its games to one person.
    proxy_names = [n for n in db.get_all_proxy_names(chat_id) if not is_stand_in(n)]
    real_members = db.get_active_members(chat_id)
    linked_lower = {l["alias_proxy_name"].lower() for l in db.list_identity_links(chat_id, status="linked")}
    discarded_lower = {n.lower() for n in list_discarded(chat_id)}
    dismissed_pairs = set()
    for d in db.list_identity_links(chat_id, status="dismissed"):
        cand_key = (str(d["canonical_user_id"]) if d["canonical_user_id"] is not None
                    else (d["canonical_proxy_name"] or "").lower())
        dismissed_pairs.add((d["alias_proxy_name"].lower(), cand_key))

    # Two distinct pools. CANDIDATES are every name still usable as a merge
    # target, which deliberately includes standalone names — that's what
    # lets a brand-new "Rohit K" be matched against the "Rohit" an admin
    # confirmed months ago as a real no-Telegram guest, instead of the
    # older name being invisible and the new one sitting unmatched forever.
    # The ALIAS pool is narrower: only names still awaiting review. A
    # standalone name is done being reviewed, so it never appears as the
    # alias (left) side of a suggestion — it can only be merged INTO.
    standalone_lower = {n.lower() for n in list_standalone(chat_id)}
    candidates_pool = [p for p in proxy_names
                       if p.lower() not in linked_lower and p.lower() not in discarded_lower]
    alias_pool = [p for p in candidates_pool if p.lower() not in standalone_lower]
    alias_pool_lower = {p.lower() for p in alias_pool}
    all_candidates = []
    # Every name is compared with every other: normalise each one once.
    norm = {n: _normalize_for_match(n) for n in candidates_pool}
    low = {n: n.lower() for n in candidates_pool}
    members_norm = [(m, [(f, _normalize_for_match(m.get(f))) for f in ("username", "first_name") if m.get(f)])
                    for m in real_members]

    for alias in alias_pool:
        # proxy <-> proxy (each unordered pair emitted once)
        for other in candidates_pool:
            if low[alias] == low[other]:
                continue
            # The alphabetical guard is what emits an unordered pair once —
            # but it's only valid when BOTH names are iterated as aliases.
            # A standalone `other` never gets its own alias pass, so
            # applying the guard to it would silently drop the pair whenever
            # the standalone name sorts earlier (e.g. "Rohit" vs "Rohit K").
            if low[other] in alias_pool_lower and low[alias] >= low[other]:
                continue
            score = lev_distance(norm[alias], norm[other])
            if score > _SUGGEST_THRESHOLD:
                continue
            # A proxy<->proxy dismissal may have been recorded in either
            # direction (whichever one was "alias" at suggestion time) —
            # this loop always emits the alphabetically-first name as
            # alias, which might not match, so check both orderings.
            if (alias.lower(), other.lower()) in dismissed_pairs or \
               (other.lower(), alias.lower()) in dismissed_pairs:
                continue
            all_candidates.append({
                "alias_proxy_name": alias, "candidate_kind": "proxy",
                "candidate_user_id": None, "candidate_proxy_name": other,
                "candidate_display_name": other, "score": score,
                "confidence": "exact_proxy" if score == 0 else "close",
            })
        # proxy <-> real member. Checked in (username, first_name) order so
        # that on a tie (e.g. both exactly 0, or both equally fuzzy) the
        # username field wins the argmin below — a username match is a
        # stronger identity signal than a first-name match, which commonly
        # collides across different people.
        for m, field_values in members_norm:
            if not field_values:
                continue
            scored = [(lev_distance(norm[alias], v), field) for field, v in field_values]
            best_score, best_field = min(scored, key=lambda t: t[0])
            if best_score > _SUGGEST_THRESHOLD:
                continue
            if (alias.lower(), str(m["user_id"])) in dismissed_pairs:
                continue
            if best_score == 0:
                confidence = "exact_username" if best_field == "username" else "exact_first_name"
            else:
                confidence = "close"
            all_candidates.append({
                "alias_proxy_name": alias, "candidate_kind": "user",
                "candidate_user_id": m["user_id"], "candidate_proxy_name": None,
                "candidate_display_name": m.get("first_name") or m.get("username") or str(m["user_id"]),
                "score": best_score, "confidence": confidence,
            })

    # Greedy cap: process best-scoring matches first, and once a name
    # (whether as alias or as a proxy candidate) is "claimed" by a
    # suggestion, skip any further weaker suggestion touching that same
    # name — bounds the list to roughly one row per unmatched name instead
    # of every pairwise match within threshold.
    all_candidates.sort(key=lambda c: c["score"])
    claimed: set[str] = set()
    result = []
    for c in all_candidates:
        involved = {c["alias_proxy_name"].lower()}
        if c["candidate_kind"] == "proxy":
            involved.add(c["candidate_proxy_name"].lower())
        if involved & claimed:
            continue
        claimed.update(involved)
        result.append(c)
    return result[:limit]


def review_queue(chat_id: int, suggestions: Optional[list] = None) -> dict:
    """The merge queue, split by whether there is anything to decide.

    In review = every guest (proxy) name that is not merged into anyone, not
    a merge target that already has aliases, not marked standalone and not
    discarded — exactly the names the web panel lists under review.

      pending  — in review AND a likely match was found (either side of a
                 suggestion): an admin should merge it or say "not a match".
                 This is the number that matters — the web badge, the panel
                 header and /group_health all show it.
      no_match — in review with no likely match: almost always a one-off
                 guest. Kept reachable (mark standalone, discard, or merge
                 by hand) so the queue can still drain to empty, but not
                 counted as pending.

    Pass `suggestions` when already computed (list_suggestions is O(n^2))."""
    if suggestions is None:
        suggestions = list_suggestions(chat_id)
    with_aliases = {(g["proxy_name"] or "").lower() for g in list_identity_groups(chat_id)
                    if g["kind"] == "proxy"}
    in_review = [i["proxy_name"] for i in list_all_identities(chat_id)
                 if i["kind"] == "proxy" and not i["merged_into"] and not i["standalone"]
                 and i["proxy_name"].lower() not in with_aliases]
    matched = set()
    for sug in suggestions:
        matched.add(sug["alias_proxy_name"].lower())
        if sug.get("candidate_kind") == "proxy" and sug.get("candidate_proxy_name"):
            matched.add(sug["candidate_proxy_name"].lower())
    return {"pending": [n for n in in_review if n.lower() in matched],
            "no_match": [n for n in in_review if n.lower() not in matched]}


def dismiss_suggestion(chat_id: int, alias_proxy_name: str, *,
                        candidate_user_id: Optional[int] = None,
                        candidate_proxy_name: Optional[str] = None,
                        admin_user_id: int, admin_name: str) -> dict:
    """Record that this specific (alias, candidate) pairing was reviewed
    and rejected. Does NOT affect the alias's ability to be suggested
    against a DIFFERENT candidate, or to be manually merged into this same
    candidate later via link_identities (only list_suggestions filters on
    dismissals)."""
    alias_proxy_name = _norm(alias_proxy_name)
    if (candidate_user_id is None) == (candidate_proxy_name is None):
        raise parameterMissing("Specify exactly one candidate to dismiss.")
    db.insert_dismissed_suggestion(
        chat_id, alias_proxy_name,
        candidate_user_id=candidate_user_id, candidate_proxy_name=candidate_proxy_name,
        created_by=admin_user_id, created_by_name=admin_name,
    )
    return {"dismissed": True}


def combined_ghost_count(chat_id: int, *, user_id: Optional[int] = None,
                          proxy_name: Optional[str] = None) -> int:
    """One person's no-shows under all their names, as the 👻 board has them.
    Used by the reconfirm prompts, the stats card and the export."""
    from services import guest_ids
    if user_id is not None:
        me = resolve_canonical(chat_id, user_id=user_id)
    else:
        me = guest_ids.who(chat_id).person(None, proxy_name)
    return next((int(r["ghost_count"] or 0) for r in db.get_ghost_leaderboard(chat_id, unnamed=True)
                 if guest_ids.same(me, {"kind": "user" if r["proxy_name"] is None else "proxy",
                                        "user_id": r["user_id"] if r["proxy_name"] is None else None,
                                        "proxy_name": r["proxy_name"]})), 0)


def _distinct_names(names) -> list:
    """Guest names with capital-only duplicates dropped ("Mohan", "mohan" →
    "Mohan"): every query they feed already matches any capitals."""
    seen, out = set(), []
    for n in names:
        if n and n.casefold() not in seen:
            seen.add(n.casefold())
            out.append(n)
    return out


def identity_stats(chat_id: int, *, user_id: Optional[int] = None,
                    proxy_name: Optional[str] = None) -> dict:
    """Combined attendance/vote/ghost stats for an identity's full alias
    group — the one entry point that can represent a group spanning BOTH a
    real user and proxy aliases, which neither services.stats.personal_stats
    nor .proxy_stats alone can do (those two are left untouched for
    single-identity callers).

    Streaks are computed over the whole group's game history at once
    (db.get_streaks_for): a run that alternates between the member's own
    vote and a merged guest name is still one unbroken run.
    """
    group = get_alias_group(chat_id, user_id=user_id, proxy_name=proxy_name)
    members: list[tuple[str, object]] = []
    if group["kind"] == "user":
        members.append(("user", group["user_id"]))
    else:
        members.append(("proxy", group["proxy_name"]))
    members.extend(("proxy", alias) for alias in group["aliases"])  # already sorted
    # Capital-only variants are one name: every query below matches any
    # capitals, so listing both would count one guest's no-shows twice.
    _keep = set(_distinct_names(i for k, i in members if k == "proxy"))
    members = [(k, i) for k, i in members if k == "user" or i in _keep]

    total_rollcalls = db.get_chat_ended_rollcall_count(chat_id)
    total_waiting = sum(db.get_waitlist_promotions(chat_id, ident) for kind, ident in members if kind == "user")
    ghost_count = (combined_ghost_count(chat_id, user_id=group["user_id"]) if group["kind"] == "user"
                   else combined_ghost_count(chat_id, proxy_name=group["proxy_name"]))

    # Every count from game history, one rule for members and guest names
    # alike: the final answer in each completed game. The user_stats counters
    # only began in 2026 and counted taps, so they showed e.g. "Played 53,
    # Voted in 43". Only waitlist promotions stay a counter — nothing in a
    # game's history records them. Several names (a member plus merged guest
    # names) count each game ONCE: an admin's guest add and their own vote on
    # the same game is one game (db.get_person_game_breakdown).
    if len(members) > 1:
        games = db.get_person_game_breakdown(
            chat_id,
            [ident for kind, ident in members if kind == "user"],
            [ident for kind, ident in members if kind == "proxy"],
        )
    elif members[0][0] == "user":
        games = db.get_user_game_breakdown(chat_id, members[0][1])
    else:
        games = db.get_proxy_stats(chat_id, members[0][1])
    sessions_attended = games["attended"]
    total_in, total_out = games["total_in"], games["total_out"]
    total_maybe, total_waitlist = games["total_maybe"], games.get("total_waitlist", 0)
    total_sessions_voted = games["total_rollcalls"]

    streaks = db.get_streaks_for(
        chat_id,
        [ident for kind, ident in members if kind == "user"],
        [ident for kind, ident in members if kind == "proxy"],
    )

    return {
        "kind": group["kind"],
        "user_id": group["user_id"],
        "proxy_name": group["proxy_name"],
        "aliases": group["aliases"],
        "total_rollcalls_in_chat": total_rollcalls,
        "sessions_attended": sessions_attended,
        "attendance_rate": _pct(sessions_attended, total_rollcalls),
        "total_in_votes": total_in,
        "total_out_votes": total_out,
        "total_maybe_votes": total_maybe,
        "total_waitlist_finals": total_waitlist,
        "total_waiting_to_in": total_waiting,
        "total_sessions_voted": total_sessions_voted,
        "voting_rate": _pct(total_sessions_voted, total_rollcalls),
        "best_streak": streaks["best_streak"],
        "current_streak": streaks["current_streak"],
        "ghost_count": ghost_count,
        "absent_limit": manager.get_absent_limit(chat_id),
        # Self-service OUT/MAYBE only, so only the member's own rows — a
        # guest name never votes for itself.
        "late_drops": (db.get_late_drop_count(chat_id, group["user_id"])
                       if group["kind"] == "user" else 0),
        # Came after the start, marked in the post-game review
        # (services/late_arrivals) — every name of this person, each game once.
        "late_arrivals": db.count_late_arrivals(
            chat_id,
            [ident for kind, ident in members if kind == "user"],
            [ident for kind, ident in members if kind == "proxy"]),
    }
