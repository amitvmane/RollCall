"""Schemas for magic-link web voting endpoints."""
from typing import List, Literal, Optional
from pydantic import BaseModel, Field


class WebUser(BaseModel):
    name: str
    comment: str = ""
    is_proxy: bool = True
    user_id: Optional[int] = Field(None, description="Telegram user id of a real member (null for a guest/proxy) — lets admin actions address namesakes exactly")


class WebTeamPlayer(BaseModel):
    key: str = Field(..., description="Player identity on the sheet: u<user id> or p<guest name>")
    name: str


class WebTeam(BaseModel):
    no: int
    label: str
    emoji: str
    players: list[WebTeamPlayer] = Field(default_factory=list)


class WebLineupSlot(BaseModel):
    pos: str = Field(..., description='"<line>:<index>"; line 0 is the keeper')
    role: str = Field(..., description="GK, DEF, MID or FWD")
    key: Optional[str] = None
    name: Optional[str] = None


class WebLineupTeam(BaseModel):
    no: int
    label: str
    emoji: str
    formation: str
    slots: list[WebLineupSlot] = Field(default_factory=list)
    subs: list[WebTeamPlayer] = Field(default_factory=list)
    captain: Optional[str] = Field(None, description="who_key of the captain")
    vice_captain: Optional[str] = Field(None, description="who_key of the vice-captain")
    batting: Optional[list[WebTeamPlayer]] = Field(None, description="Cricket: the batting order")


class WebLineupRole(BaseModel):
    code: str
    label: str
    emoji: str


class WebLineup(BaseModel):
    available: bool = False
    sport: Optional[str] = None
    kind: Optional[str] = Field(None, description="'pitch' (football: spots and formations) or 'roles' (cricket)")
    layout: str = Field("faceoff", description="'faceoff': 2 teams on one pitch; 'boards': a half-pitch per team (3–4 teams)")
    roles: list[WebLineupRole] = Field(default_factory=list, description="Cricket: the roles a player can have")
    side: Optional[int] = Field(None, description="Players per side")
    side_min: Optional[int] = Field(None, description="Fewest players per side for this sport")
    side_max: Optional[int] = Field(None, description="Most players per side for this sport")
    side_auto: bool = True
    court: bool = Field(False, description="Basketball: a court with PG/SG/SF/PF/C, no formation choice")
    options: list[str] = Field(default_factory=list, description="Formations for this side size")
    locked: bool = False
    placed: int = 0
    teams: list[WebLineupTeam] = Field(default_factory=list)
    text: str = Field("", description="Copy-ready text of the lineup")


class WebTeamVersion(BaseModel):
    no: int = Field(..., description="Version number (each Publish saves the next)")
    by: str = ""
    at: Optional[str] = None
    ago: str = ""
    teams: int = 2
    sizes: str = Field("", description="Players per team, e.g. '6 · 6'")
    changes: list[str] = Field(default_factory=list, description="What restoring it would change, e.g. 'Ravi B → A'")


class WebTeamChange(BaseModel):
    by: str = ""
    text: str = Field("", description="e.g. 'moved Amit to Team B', 'reshuffled the teams'")
    at: Optional[str] = None
    ago: str = ""


class WebTeams(BaseModel):
    formed: bool = False
    count: int = 2
    locked: bool = False
    locked_by: Optional[str] = Field(None, description="'admin' or 'game' when locked")
    published_at: Optional[str] = None
    players_in: int = 0
    teams: list[WebTeam] = Field(default_factory=list)
    lineup: Optional[WebLineup] = Field(None, description="The pitch view, when the group plays a sport and has 2–4 teams")
    versions: list[WebTeamVersion] = Field(default_factory=list,
                                           description="Published versions still saved, newest first (restore while unlocked)")
    changes_log: list[WebTeamChange] = Field(default_factory=list,
                                             description="The game's last team changes, newest first (with the versions)")


class WebRollcallResponse(BaseModel):
    rollcall_id: int
    web_token: str = ""
    title: str
    finalize_date: Optional[str] = None
    finalize_epoch: Optional[float] = None
    limit: Optional[int] = None
    location: Optional[str] = None
    fee: Optional[str] = None
    fee_per_head: Optional[str] = Field(None, description="The fee split over the IN list; null when it can't be read or nobody is IN")
    weather: Optional[str] = None
    teams: Optional[WebTeams] = None
    in_list: list[WebUser] = Field(default_factory=list, alias="in")
    out_list: list[WebUser] = Field(default_factory=list, alias="out")
    maybe_list: list[WebUser] = Field(default_factory=list, alias="maybe")
    waiting_list: list[WebUser] = Field(default_factory=list, alias="waiting")

    model_config = {"populate_by_name": True}


class UpcomingRollcall(BaseModel):
    name: str
    title: Optional[str] = None
    schedule_day: Optional[str] = None
    schedule_time: Optional[str] = None
    recurrence_type: str = "weekly"
    event_day: Optional[str] = None
    event_time: Optional[str] = None
    location: Optional[str] = None
    fee: Optional[str] = None
    limit: Optional[int] = None
    # Set only for a one-time entry (Schedule -> Once) — a UTC ISO datetime,
    # the exact fire time, as opposed to schedule_day/schedule_time's
    # "next occurrence of this weekday" for a recurring template.
    scheduled_at: Optional[str] = None
    # When it opens next (UTC ISO), whatever the recurrence — worked out in
    # the group's timezone by the scheduler's own rule. The page shows this.
    next_open_at: Optional[str] = None


class WebGroupResponse(BaseModel):
    group_token: str
    group_name: str = ""
    rollcalls: list[WebRollcallResponse]
    upcoming: list[UpcomingRollcall] = Field(default_factory=list)
    shh_mode: bool = False
    dues_enabled: bool = False
    # money.meta: {code, symbol, decimals} — every amount on the page is in
    # the group's smallest unit; the page divides by 10**decimals to show it.
    currency: Optional[dict] = None
    bot_username: str = ""
    timezone: str = "Asia/Kolkata"
    admin_rights: bool = False
    ghost_tracking_enabled: bool = True
    absent_limit: int = 1
    vote_digest_hours: int = 0
    weather_alerts: bool = False
    late_tagging: bool = True     # tag late players / no-shows after the review (on unless switched off)
    teams_enabled: bool = False
    sport: Optional[str] = None   # services/lineup.SPORTS key; None = plain team lists
    activity: str = "event"       # services/lineup.ACTIVITIES: event | game | football | hockey | futsal | basketball | cricket
    join_approval: bool = False   # joining from the link needs an admin's OK
    buzz_mute_after: int = 3      # skip members after N unanswered buzzes; 0 = never
    web_only: bool = False        # no Telegram chat behind this group


class WebGroupSettingsRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the admin making the change", max_length=4096)
    shh_mode: Optional[bool] = Field(None, description="Silent mode — suppresses per-vote bot notifications")
    timezone: Optional[str] = Field(None, description="IANA timezone, e.g. Asia/Kolkata — usually the admin's browser-detected zone", max_length=64)
    admin_rights: Optional[bool] = Field(None, description="Admin-only mode — restricts bot commands to Telegram admins")
    ghost_tracking_enabled: Optional[bool] = Field(None, description="Track members who RSVP IN but don't show up")
    absent_limit: Optional[int] = Field(None, ge=1, le=99, description="Missed sessions before a ghost warning triggers")
    vote_notices: Optional[Literal["each", "bundled", "silent"]] = Field(
        None, description="One message per vote, a bundled summary every vote_digest_hours, or silent")
    vote_digest_hours: Optional[int] = Field(None, ge=1, le=48, description="Hours between bundled summaries (with vote_notices=bundled)")
    weather_alerts: Optional[bool] = Field(None, description="Forecast heads-up before games with a location")
    late_tagging: Optional[bool] = Field(None, description="After the post-game review, tag late players and no-shows")
    teams_enabled: Optional[bool] = Field(None, description="Teams on/off for the group (off by default)")
    sport: Optional[Literal["football", "hockey", "futsal", "basketball", "cricket", "none"]] = Field(
        None, description="football: 2–4 teams on a pitch; cricket: a role per player; none: plain lists")
    activity: Optional[Literal["event", "game", "football", "hockey", "futsal", "basketball", "cricket"]] = Field(
        None, description="What the group does — event: no teams; game: team lists; football: teams on a "
                          "pitch; cricket: a role per player. Sets teams_enabled and sport together")
    join_approval: Optional[bool] = Field(
        None, description="Joining from the group link needs an admin's approval; web votes from members only")
    buzz_mute_after: Optional[int] = Field(
        None, ge=0, le=20, description="Skip members from buzzes/reminders after N unanswered buzzes; 0 = never")


class ScheduledRollcallRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the admin", max_length=4096)
    title: str = Field(..., min_length=1, max_length=200, description="Rollcall title")
    scheduled_at: str = Field(..., description="ISO 8601 UTC datetime when the rollcall should auto-start, e.g. 2026-07-01T09:00:00Z", max_length=40)
    location: Optional[str] = Field(None, max_length=200)
    fee: Optional[str] = Field(None, max_length=50)
    limit: Optional[int] = Field(None, ge=1, le=1000)
    event_day: Optional[str] = Field(None, description="Weekday to auto-close on (both-or-neither with event_time)", max_length=16)
    event_time: Optional[str] = Field(None, description="HH:MM to auto-close at (both-or-neither with event_day)", max_length=8)
    offset_days: Optional[int] = Field(None, ge=0, description="Alternative to event_day/event_time: close N days after opening")
    offset_hours: Optional[int] = Field(None, ge=0)
    offset_minutes: Optional[int] = Field(None, ge=0)
    save_as_template: Optional[str] = Field(
        None, max_length=50,
        description="If set, also keeps a reusable template under this name. "
                    "Omit it (the default) and nothing is left in /templates "
                    "once this fires — same choice /schedule_once's Telegram "
                    "command and start-rollcall's save_as_template both offer."
    )


class ScheduledRollcallItem(BaseModel):
    id: int
    title: str
    scheduled_at: str
    created_by_name: str
    # Populated when `title` references a saved template (the unified "New
    # Rollcall" flow's one-time path always does) — the template's real
    # display fields for a richer list item than the bare technical name.
    display_title: Optional[str] = None
    location: Optional[str] = None
    fee: Optional[str] = None
    limit: Optional[int] = None


class ScheduledRollcallsResponse(BaseModel):
    items: List[ScheduledRollcallItem] = Field(default_factory=list)


class ScheduledRollcallCreateResponse(BaseModel):
    id: int
    title: str
    scheduled_at: str
    template_name: Optional[str] = Field(None, description="Internal template name — a reserved, hidden one unless save_as_template was given")
    persistent: bool = Field(False, description="True if save_as_template was given and a real, reusable template was kept")


class WebEndRollcallResponse(BaseModel):
    ended: int = Field(..., description="1-based rollcall number that was ended")


class WebVoteRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=64, description="Display name for the voter")
    vote: Literal["in", "out", "maybe"]
    # A raw tg_user_id is no longer trusted on its own — attributing a vote to a
    # real Telegram account requires a signed identity token proving that
    # account. Without one the vote is recorded as a name-only proxy entry.
    id_token: Optional[str] = Field(None, description="Signed identity token to attribute the vote to a real Telegram user", max_length=4096)
    # Telegram @handle (without @) passed alongside the name so the model can
    # format "First (@handle)" when a proxy with the same first name exists.
    username: Optional[str] = Field(None, max_length=64, description="Telegram username (without @) for display-name disambiguation")
    comment: Optional[str] = Field(None, max_length=100, description="Optional note to attach to the vote")
    surface: Optional[str] = Field(None, max_length=16, description="Where the page runs: miniapp, browser or app (installed) — for usage stats only")


class WebProxyVoteRequest(BaseModel):
    """Admin casts a vote on behalf of a non-Telegram member (web parity for
    /sif /sof /smf). The actor is resolved from the signed id_token, never
    from a client-supplied id."""
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    rollcall_num: int = Field(..., ge=1, description="1-based rollcall number")
    rollcall_id: Optional[int] = Field(None, description="Db id of the rollcall the page was showing. Wins over rollcall_num, whose position shifts when an earlier rollcall closes; 409 if it has closed")
    proxy_name: str = Field(..., min_length=1, max_length=64, description="Name of the member being voted for")
    vote: Literal["in", "out", "maybe"]
    comment: Optional[str] = Field(None, max_length=100, description="Optional note to attach to the vote")
    surface: Optional[str] = Field(None, max_length=16, description="Where the page runs: miniapp, browser or app (installed) — for usage stats only")


class WebRemoveUserRequest(BaseModel):
    """Web parity for the admin console's per-voter remove action."""
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    rollcall_num: int = Field(..., ge=1, description="1-based rollcall number")
    rollcall_id: Optional[int] = Field(None, description="Db id of the rollcall the page was showing. Wins over rollcall_num, whose position shifts when an earlier rollcall closes; 409 if it has closed")
    name: str = Field(..., min_length=1, max_length=64, description="Display name or @username of the user to remove")
    user_id: Optional[int] = Field(None, description="Exact Telegram user id of a real member — wins over name, which can't tell two same-named members apart")
    is_proxy: Optional[bool] = Field(None, description="True → `name` is the exact proxy/guest name")


class WebMoveUserRequest(BaseModel):
    """Web parity for the admin console's per-voter move-to-list action."""
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    rollcall_num: int = Field(..., ge=1, description="1-based rollcall number")
    rollcall_id: Optional[int] = Field(None, description="Db id of the rollcall the page was showing. Wins over rollcall_num, whose position shifts when an earlier rollcall closes; 409 if it has closed")
    name: str = Field(..., min_length=1, max_length=64, description="Display name or @username to match")
    user_id: Optional[int] = Field(None, description="Exact Telegram user id of a real member — wins over name, which can't tell two same-named members apart")
    is_proxy: Optional[bool] = Field(None, description="True → `name` is the exact proxy/guest name")
    new_status: Literal["in", "out", "maybe"]


class WebHeartbeatRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=64, description="Client-generated session UUID (per browser tab)")
    surface: Optional[str] = Field(None, max_length=16, description="Where the page runs: miniapp, browser or app (installed) — for usage stats only")


class WebPresenceResponse(BaseModel):
    active_now: int = 0
    total_views: int = 0
    rev: str = Field("", description="Fingerprint of everything the group page shows (services/sync.chat_rev); the page reloads when it changes")


# ── Public stats schemas (no auth required, served via group token) ───────────

class WebStatsPersonal(BaseModel):
    """Personal stats for the currently identified user."""
    rank: Optional[int] = None
    total_participants: int = 0
    sessions_attended: int = 0
    total_rollcalls_in_chat: int = 0
    attendance_rate: Optional[float] = None
    voting_rate: Optional[float] = None
    best_streak: int = 0
    current_streak: int = 0
    ghost_count: int = 0
    late_drops: int = 0
    late_arrivals: int = 0
    total_in_votes: int = 0
    total_out_votes: int = 0
    total_maybe_votes: int = 0
    total_waiting_to_in: int = 0
    recent_sessions: List[dict] = Field(default_factory=list)


class WebStatsLeaderEntry(BaseModel):
    rank: int
    display_name: Optional[str] = None
    user_id: Optional[int] = None
    kind: str = "real"
    sessions_attended: int = 0
    total_sessions_voted: int = 0
    attendance_rate: Optional[float] = None
    voting_rate: Optional[float] = None
    badges: List[str] = Field(default_factory=list)


class WebStatsFillDay(BaseModel):
    weekday: str = ""                    # "" on a day-unknown row
    limit: Optional[int] = None          # one row per (game day, limit); None = no limit
    games: int = 0
    limited_games: int = 0
    filled: int = 0
    fill_pct: Optional[int] = None
    avg_in: float = 0.0
    avg_limit: Optional[float] = None
    median_fill_seconds: Optional[int] = None
    peak_signups: int = 0                # most who wanted in, waitlist included


class WebStatsFillDays(BaseModel):
    """Which weekdays fill up to the limit (services.stats.fill_by_weekday)."""
    days: Optional[int] = None
    weekdays: List[WebStatsFillDay] = Field(default_factory=list)
    # No game time, no day in the title — kept out of the weekday rows, per limit.
    unknown_day: List[WebStatsFillDay] = Field(default_factory=list)
    unknown_day_hint: str = ""
    best: Optional[str] = None
    best_limit: Optional[int] = None
    worst: Optional[str] = None
    worst_limit: Optional[int] = None
    single_limit: bool = True
    by_day: List[dict] = Field(default_factory=list)   # {weekday, filled, games, fill_pct}, all limits together
    by_day_note: str = ""                # services.stats.fill_by_day_note, shared with /stats days
    one_off_games: int = 0               # (day, limit) played once — folded out of weekdays
    one_off_days: List[str] = Field(default_factory=list)
    one_off_note: str = ""               # services.stats.fill_one_off_note, shared with /stats days
    title_dated_games: int = 0           # no game time set — dated by the weekday in the title
    undated_games: int = 0               # games in unknown_day
    dating_note: str = ""                # services.stats.fill_dating_note, shared with /stats days
    total_games: int = 0
    limited_games: int = 0


class WebStatsHistoryEntry(BaseModel):
    id: Optional[int] = None
    title: Optional[str] = None
    ended_at: Optional[str] = None
    in_count: int = 0
    out_count: int = 0
    maybe_count: int = 0
    is_cancelled: bool = False


class WebStatsGhostEntry(BaseModel):
    name: Optional[str] = None
    ghost_count: int = 0
    user_id: Optional[int] = None
    proxy_name: Optional[str] = None


class WebStatsLateDropEntry(BaseModel):
    name: Optional[str] = None
    late_drops: int = 0
    user_id: Optional[int] = None


class WebMemberStatsResponse(BaseModel):
    """Another member's (or guest's) stats — signed-in members of the group."""
    display_name: str
    kind: str = "real"
    personal: WebStatsPersonal


class WebStatsResponseTimeEntry(BaseModel):
    user_id: int
    display_name: Optional[str] = None
    username: Optional[str] = None
    median_response_seconds: int = 0
    avg_response_seconds: int = 0
    best_response_seconds: int = 0
    rollcall_count: int = 0


class WebStatsResponseTimeRecord(BaseModel):
    """The single fastest first vote in the group's history."""
    user_id: int
    display_name: Optional[str] = None
    username: Optional[str] = None
    seconds: int = 0


class WebStatsPeakSlot(BaseModel):
    weekday: str
    hour: int
    label: str
    votes: int = 0
    share: int = 0


class WebStatsVotePeak(BaseModel):
    """When the group votes — busiest weekday/hour in the game's timezone."""
    days: int = 90
    total_votes: int = 0
    by_hour: List[int] = Field(default_factory=list)
    by_weekday: List[int] = Field(default_factory=list)
    top_slots: List[WebStatsPeakSlot] = Field(default_factory=list)
    busiest_hour: Optional[int] = None
    busiest_hour_label: Optional[str] = None
    busiest_day: Optional[str] = None


class WebGroupStatsResponse(BaseModel):
    total_rollcalls: int = 0
    avg_attendance: float = 0.0
    total_participants: int = 0
    real_participants: int = 0
    proxy_participants: int = 0
    real_attendance_slots: int = 0
    proxy_attendance_slots: int = 0
    waitlist_promotions: int = 0
    leaderboard: List[WebStatsLeaderEntry] = Field(default_factory=list)
    ghost_leaderboard: List[WebStatsGhostEntry] = Field(default_factory=list)
    late_drop_leaderboard: List[WebStatsLateDropEntry] = Field(default_factory=list)
    late_drop_hours: int = 6
    recent_history: List[WebStatsHistoryEntry] = Field(default_factory=list)
    response_time_leaderboard: List[WebStatsResponseTimeEntry] = Field(default_factory=list)
    response_time_record: Optional[WebStatsResponseTimeRecord] = None
    response_time_min_votes: int = 0
    vote_peak: Optional[WebStatsVotePeak] = None
    personal: Optional[WebStatsPersonal] = None
    fill_days: Optional[WebStatsFillDays] = None
    app_usage: Optional[dict] = None   # services.app_usage.summary


# ── Web push schemas ──────────────────────────────────────────────────────────

class PushSubscribeKeys(BaseModel):
    p256dh: str = Field(..., max_length=256)
    auth: str = Field(..., max_length=256)


class PushSubscribeRequest(BaseModel):
    endpoint: str = Field(..., min_length=10, max_length=1024)
    keys: PushSubscribeKeys
    id_token: Optional[str] = Field(
        None,
        description=(
            "Signed identity token. The Telegram user_id is derived from it, "
            "never taken from the request body — with a raw id, anyone holding "
            "the group's magic link could file a subscription under another "
            "member's identity. Omitted for guest subscribers, who get an "
            "unlinked subscription exactly as before."
        ),
        max_length=4096,
    )
    guest_name: Optional[str] = Field(
        None, max_length=64,
        description="The name a guest votes under on this browser, so 'you're IN "
                    "from the waitlist' can reach someone without Telegram. "
                    "Ignored when id_token verifies.",
    )


class PushUnsubscribeRequest(BaseModel):
    endpoint: str = Field(..., min_length=10, max_length=2048)


class PushStatusRequest(BaseModel):
    endpoint: str = Field(..., min_length=10, max_length=2048)


class PushStatusResponse(BaseModel):
    subscribed: bool


class PushRelinkRequest(BaseModel):
    endpoint: str = Field(..., min_length=10, max_length=2048)


class VapidPublicKeyResponse(BaseModel):
    public_key: str


class WebStartRollcallRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the admin starting the rollcall", max_length=4096)
    title: str = Field(..., min_length=1, max_length=200, description="Rollcall title")
    location: Optional[str] = Field(None, max_length=200)
    fee: Optional[str] = Field(None, max_length=50)
    limit: Optional[int] = Field(None, ge=1, le=1000)
    event_day: Optional[str] = Field(None, description="Weekday name the event happens on — used to auto-close (both-or-neither with event_time). Ignored if finalize_at is set.", max_length=16)
    event_time: Optional[str] = Field(None, description="HH:MM the event happens at — used to auto-close (both-or-neither with event_day). Ignored if finalize_at is set.", max_length=8)
    finalize_at: Optional[str] = Field(None, description="UTC ISO 8601 datetime — exact one-time close time, for a rollcall that doesn't recur. Takes precedence over event_day/event_time.", max_length=40)
    save_as_template: Optional[str] = Field(None, max_length=50, description="If set, also saves these fields as a reusable template under this name")


class WebEndRollcallRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the admin ending the rollcall", max_length=4096)
    rollcall_num: int = Field(1, ge=1, description="1-based rollcall number to end (defaults to first)")
    rollcall_id: Optional[int] = Field(None, description="DB id of the rollcall the page showed. When given, the server acts on THAT rollcall wherever it now sits (409 if it has closed) instead of trusting rollcall_num, which shifts when another rollcall ends first")


class WebCancelRollcallRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the admin cancelling the rollcall", max_length=4096)
    rollcall_num: int = Field(1, ge=1, description="1-based rollcall number to cancel (defaults to first)")
    rollcall_id: Optional[int] = Field(None, description="DB id of the rollcall the page showed. When given, the server acts on THAT rollcall wherever it now sits (409 if it has closed) instead of trusting rollcall_num, which shifts when another rollcall ends first")
    reason: Optional[str] = Field(None, max_length=200, description="Optional free-text reason (e.g. 'rain', 'low count')")


class WebCancelRollcallResponse(BaseModel):
    cancelled: int = Field(..., description="1-based rollcall number that was cancelled")


class WebAdminStatusResponse(BaseModel):
    is_admin: bool
    signed_in: bool = Field(True, description="false: the sign-in sent has expired or was ended, so it says nothing about who is an admin")


class WebTemplateResponse(BaseModel):
    """Template status for the group web page's admin-only editor
    (self-serve, id_token-gated; the separate token-gated /admin/ console
    is a bottleneck for non-owner group admins, so this lives on the page
    every web admin already has self-serve access to). Covers both the
    template's content and its recurring schedule."""
    name: str
    title: Optional[str] = None
    location: Optional[str] = None
    fee: Optional[str] = None
    limit: Optional[int] = None
    schedule_enabled: bool = False
    schedule_day: Optional[str] = None
    schedule_time: Optional[str] = None
    recurrence_type: str = "weekly"
    event_day: Optional[str] = None
    event_time: Optional[str] = None
    last_scheduled_date: Optional[str] = None
    schedule_expires_at: Optional[str] = None
    next_open_at: Optional[str] = Field(None, description="When the schedule opens it next, UTC ISO")


class WebCanonicalRef(BaseModel):
    """A resolved canonical identity — either a real Telegram user or a
    proxy name acting as the merge target for other aliases."""
    kind: Literal["user", "proxy"]
    user_id: Optional[int] = None
    proxy_name: Optional[str] = None


class WebIdentityItem(BaseModel):
    """One mergeable identity in the chat: an active real member, or a
    proxy name ever used. merged_into is None when this identity IS
    itself canonical (unmerged, or the target other aliases point at)."""
    kind: Literal["user", "proxy"]
    user_id: Optional[int] = None
    proxy_name: Optional[str] = None
    display_name: str
    merged_into: Optional[WebCanonicalRef] = None
    proxy_count: Optional[int] = None
    proxy_last_seen: Optional[str] = None
    standalone: bool = False  # confirmed real person, out of the review queue but still a merge target
    account_name: Optional[str] = None  # a member an admin renamed: their own account's name


class WebIdentityGroupResponse(BaseModel):
    """A canonical identity plus every alias currently merged into it."""
    kind: Literal["user", "proxy"]
    user_id: Optional[int] = None
    proxy_name: Optional[str] = None
    aliases: List[str] = Field(default_factory=list)
    display_name: str = ""


class WebIdentityListResponse(BaseModel):
    identities: List[WebIdentityItem]
    groups: List[WebIdentityGroupResponse]
    discarded: List[str] = Field(default_factory=list)
    standalone: List[str] = Field(default_factory=list)


class WebGuestName(BaseModel):
    name: str
    count: int = 0
    last_seen: Optional[str] = None


class WebGuestNamesResponse(BaseModel):
    guests: List[WebGuestName]


class WebIdentitySuggestion(BaseModel):
    alias_proxy_name: str
    candidate_kind: Literal["user", "proxy"]
    candidate_user_id: Optional[int] = None
    candidate_proxy_name: Optional[str] = None
    candidate_display_name: str
    score: int
    confidence: Literal["exact_username", "exact_first_name", "exact_proxy", "close"] = "close"


class WebIdentitySuggestionsResponse(BaseModel):
    suggestions: List[WebIdentitySuggestion]
    # services.identity.review_queue: names with a likely match (need a
    # decision) vs names with none (one-off guests). pending_count is the
    # number the admin menu badge and /group_health show.
    pending_names: List[str] = Field(default_factory=list)
    no_match_names: List[str] = Field(default_factory=list)
    pending_count: int = 0


class WebMergeIdentityRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    alias_proxy_name: str = Field(..., max_length=40, description="Proxy name being folded in")
    canonical_user_id: Optional[int] = Field(None, description="Merge target: a real Telegram user")
    canonical_proxy_name: Optional[str] = Field(None, max_length=40, description="Merge target: another proxy name")


class WebRenameRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    user_id: Optional[int] = Field(None, description="A member")
    guest: Optional[str] = Field(None, max_length=64, description="Or a guest, by name")
    new_name: Optional[str] = Field(None, max_length=64, description="null: a member's own account name again")


class WebRenameResponse(BaseModel):
    old: str
    new: str
    changed: bool
    past_games: int = 0      # a guest's earlier games that came along
    only_game: Optional[str] = None   # a "+1": named in this game only


class WebGuestGame(BaseModel):
    rollcall_id: int
    title: str
    day: str
    name: str
    status: str
    open: bool


class WebGuestGamesResponse(BaseModel):
    guest: str
    games: list[WebGuestGame]


class WebSplitRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    guest: str = Field(..., max_length=64)
    other: str = Field(..., max_length=64, description="Who the picked games belong to")
    rollcall_ids: list[int] = Field(..., max_length=2000)


class WebSplitResponse(BaseModel):
    guest: str
    other: str
    moved: int
    guest_balance: int
    other_balance: int


class WebUnmergeIdentityRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    alias_proxy_name: str = Field(..., max_length=40)


class WebUnmergeIdentityResponse(BaseModel):
    unmerged: bool


class WebDismissSuggestionRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    alias_proxy_name: str = Field(..., max_length=40)
    candidate_user_id: Optional[int] = None
    candidate_proxy_name: Optional[str] = Field(None, max_length=40)


class WebDismissSuggestionResponse(BaseModel):
    dismissed: bool


class WebDiscardIdentityRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    alias_proxy_name: str = Field(..., max_length=40, description="Invalid/garbage proxy name to hide")


class WebDiscardIdentityResponse(BaseModel):
    discarded: bool


class WebUndiscardIdentityRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    alias_proxy_name: str = Field(..., max_length=40)


class WebUndiscardIdentityResponse(BaseModel):
    restored: bool


class WebStandaloneIdentityRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    alias_proxy_name: str = Field(
        ..., max_length=40,
        description="Proxy name confirmed to be a real person with no Telegram account")


class WebStandaloneIdentityResponse(BaseModel):
    standalone: bool


class WebUnstandaloneIdentityRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    alias_proxy_name: str = Field(..., max_length=40)


class WebUnstandaloneIdentityResponse(BaseModel):
    restored: bool


class WebSetScheduleRequest(BaseModel):
    """When the template auto-opens a new rollcall — distinct from
    WebUpdateTemplateRequest.event_day/event_time, which is when the game
    itself happens and is used to auto-close it."""
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    recurrence_type: Literal["daily", "weekly", "biweekly", "monthly"] = "weekly"
    schedule_day: Optional[str] = Field(None, description="Weekday name (weekly/biweekly) — ignored for monthly/daily", max_length=16)
    schedule_time: str = Field(..., description="HH:MM local time", max_length=8)
    monthly_day: Optional[int] = Field(None, ge=1, le=31, description="Day of month (monthly only)")
    expires_at: Optional[str] = Field(None, description="\"YYYY-MM-DD\" — schedule auto-disables after this date (template stays). Defaults to 1 year out if omitted.", max_length=40)


class WebToggleScheduleRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)


class WebUpdateTemplateRequest(BaseModel):
    """Full-form update of a template's content — unlike the token-gated
    REST API's upsert_template contract, this route always receives every
    field from the web editor, so a blank/omitted field here means "clear
    it", not "leave unchanged" (see web_update_template's translation to
    services.templates.upsert_template's own None=preserve / ""=clear
    convention).

    event_day/event_time are the game's own day+time (used to auto-close a
    rollcall started from this template) — distinct from schedule_day/
    schedule_time on WebSetScheduleRequest, which control when the rollcall
    auto-opens."""
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    title: Optional[str] = Field(None, max_length=200)
    location: Optional[str] = Field(None, max_length=200)
    fee: Optional[str] = Field(None, max_length=50)
    limit: Optional[int] = Field(None, ge=0, le=1000, description="0 clears the cap (no valid real limit is 0)")
    event_day: Optional[str] = Field(None, description="Weekday name the event itself happens on (used for auto-close)", max_length=16)
    event_time: Optional[str] = Field(None, description="HH:MM the event itself happens at (used for auto-close)", max_length=8)
    # Alternative to event_day/event_time for a one-time close time (the New
    # Rollcall modal's Schedule -> Once path uses this instead of a weekday,
    # since "next Xday" doesn't make sense for a single specific occurrence
    # — see services.templates.start_template's offset fallback). Unlike the
    # fields above, these follow plain None=leave-unchanged semantics rather
    # than this route's blank-clears convention, since only one caller sets
    # them today and always sends the full trio together when relevant.
    offset_days: Optional[int] = Field(None, ge=0, description="Days after the rollcall opens that it should auto-close")
    offset_hours: Optional[int] = Field(None, ge=0, le=23, description="Hours (in addition to offset_days) after opening that it should auto-close")
    offset_minutes: Optional[int] = Field(None, ge=0, le=59, description="Minutes (in addition to offset_days/hours) after opening that it should auto-close")


class WebStartTemplateRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    extra_title: Optional[str] = Field(None, max_length=200, description="Optional suffix appended to the template's base title")


# ── Ghost review (post-session no-show marking) ──────────────────────────────

class WebGhostCandidate(BaseModel):
    """One person who can be marked a no-show for a session."""
    user_id: Optional[int] = Field(None, description="Telegram user id; null for a proxy/guest")
    proxy_name: Optional[str] = Field(None, description="Proxy name (added via /sif); null for a real user")
    name: str = Field(..., description="Display name")
    was_out: bool = Field(False, description="Ended the session in the OUT list — a late drop-out, shown separately")
    recorded: bool = Field(False, description="Already a no-show for this game (charged the no-show penalty) — stays one")


class WebGhostSession(BaseModel):
    """An ended rollcall still waiting to be reviewed."""
    rollcall_id: int
    title: str
    ended_at: Optional[str] = None
    candidates: List[WebGhostCandidate] = Field(default_factory=list)


class WebGhostSessionsResponse(BaseModel):
    ghost_tracking_enabled: bool = Field(..., description="False → reviewing does nothing; the UI should say so")
    autoforgive_days: int = Field(..., description="Unreviewed sessions are treated as 'everyone attended' after this many days; 0 disables")
    sessions: List[WebGhostSession] = Field(default_factory=list)


class WebGhostReviewRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the acting web admin", max_length=4096)
    rollcall_id: int = Field(..., description="Which ended rollcall is being reviewed")
    ghost_user_ids: List[int] = Field(default_factory=list, description="Real members who did not show")
    ghost_proxy_names: List[str] = Field(default_factory=list, description="Proxy/guest names who did not show")
    late_user_ids: List[int] = Field(default_factory=list, description="Members who came after the start (on the IN list)")
    late_proxy_names: List[str] = Field(default_factory=list, description="Guests who came after the start")


class WebGhostReviewResponse(BaseModel):
    ghosts: int = Field(..., description="How many no-shows were recorded")
    forgiven: int = Field(..., description="How many attendees had one past absence cleared")
    late: int = Field(0, description="How many were marked late (services/late_arrivals)")
    lines: List[str] = Field(default_factory=list, description="Human-readable summary, one line per no-show")


# ── Web-admin roles ──────────────────────────────────────────────────────────

class WebAdminEntry(BaseModel):
    tg_user_id: int
    tg_name: Optional[str] = None
    role: str = Field("admin", description="'owner' or 'admin'")
    added_at: Optional[str] = None
    is_you: bool = Field(False, description="True for the caller's own row")


class WebAdminListResponse(BaseModel):
    admin_source: str = Field(..., description="'platform' = Telegram decides, 'local' = this list decides")
    you_are_owner: bool
    admins: List[WebAdminEntry] = Field(default_factory=list)


class WebSetAdminRoleRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the acting owner", max_length=4096)
    tg_user_id: int = Field(..., description="Whose role to change")
    role: str = Field(..., description="'owner' or 'admin'", max_length=16)


class WebHealthItem(BaseModel):
    level: Literal["ok", "warn", "info"]
    text: str
    fix: str = ""


class WebHealthResponse(BaseModel):
    items: list[WebHealthItem]
    warnings: int


class WebTeammate(BaseModel):
    name: str
    games: int


class WebRecapResponse(BaseModel):
    name: str = ""
    games_played: int
    games_total: int
    attendance_rate: Optional[float] = None
    current_streak: int = 0
    best_streak: int = 0
    late_drops: int = 0
    form: list[str] = Field(default_factory=list)
    teammates: list[WebTeammate] = Field(default_factory=list)
    dues_balance: Optional[float] = None
    currency: Optional[dict] = None     # money.meta: {code, symbol, decimals}
    text: str


class WebWeatherResponse(BaseModel):
    ok: bool
    text: str


class WebTeamsActionRequest(BaseModel):
    action: Literal["form", "reshuffle", "move", "swap", "lock", "unlock", "publish",
                    "lineup_side", "lineup_formation", "lineup_place", "lineup_fill", "lineup_clear",
                    "lineup_captain", "lineup_bat", "restore", "clear_versions"]
    version: Optional[int] = Field(None, ge=1, description="restore: the version number")
    count: Optional[int] = Field(None, ge=2, le=4, description="form: number of teams")
    who_key: Optional[str] = Field(None, max_length=200, description="move/swap: the player")
    with_key: Optional[str] = Field(None, max_length=200, description="swap: the player on another team")
    team_no: Optional[int] = Field(None, ge=1, le=4, description="move / lineup_place / lineup_formation: the team")
    side: Optional[int] = Field(None, ge=4, le=11, description="lineup_side: players per side")
    formation: Optional[str] = Field(None, max_length=12, description="lineup_formation: e.g. 2-3-1")
    position: Optional[str] = Field(None, max_length=8, description='lineup_place: "<line>:<index>" (pitch) or WK/BAT/AR/BOWL (cricket); empty = sub / no role. lineup_captain: C or VC. lineup_bat: up or down')
    post_as: Optional[Literal["text", "picture"]] = Field(None, description="publish: text (default) or a picture of the pitch")


class WebTeamsResponse(WebTeams):
    message: str = ""
