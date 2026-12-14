"""Pydantic response models for stats, ghost, and settings routes."""

from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, Field


# ─── Stats ────────────────────────────────────────────────────────────────────

class PersonalStatsResponse(BaseModel):
    user_id: int
    total_rollcalls_in_chat: int
    sessions_attended: int
    attendance_rate: Optional[float] = None
    total_in_votes: int = 0
    total_out_votes: int = 0
    total_maybe_votes: int = 0
    total_sessions_voted: int = 0
    voting_rate: Optional[float] = None
    total_waiting_to_in: int = 0
    best_streak: int = 0
    current_streak: int = 0
    ghost_count: int = 0
    late_drops: int = 0
    late_arrivals: int = 0


class TopAttendee(BaseModel):
    name: Optional[str]
    sessions: int
    attendance_rate: Optional[float]


class GhostEntry(BaseModel):
    name: Optional[str]
    ghost_count: int


class LateDropEntry(BaseModel):
    name: Optional[str]
    late_drops: int


class GroupStatsResponse(BaseModel):
    total_rollcalls: int
    real_attendance_slots: int = 0
    proxy_attendance_slots: int = 0
    total_attendance_slots: int = 0
    real_participants: int = 0
    proxy_participants: int = 0
    avg_attendance: float = 0.0
    real_vote_in: int = 0
    real_vote_out: int = 0
    real_vote_maybe: int = 0
    proxy_in: int = 0
    proxy_out: int = 0
    proxy_maybe: int = 0
    waitlist_promotions: int = 0
    # Busiest weekday/hour members vote (services.stats.voting_peak_times).
    vote_peak: Optional[Dict[str, Any]] = None
    top_attendees: List[TopAttendee]
    ghost_leaderboard: List[GhostEntry]
    late_drop_leaderboard: List[LateDropEntry] = Field(default_factory=list)
    late_drop_hours: int = 6


class LeaderboardEntry(BaseModel):
    rank: int
    display_name: Optional[str] = None
    username: Optional[str] = None
    user_id: Optional[int] = None
    kind: str = "real"
    sessions_attended: int = 0
    total_sessions_voted: int = 0
    attendance_rate: Optional[float] = None
    voting_rate: Optional[float] = None


class HistoryEntry(BaseModel):
    id: Optional[int]
    title: Optional[str]
    ended_at: Optional[str]
    in_count: int
    out_count: int
    maybe_count: int
    is_cancelled: bool = False


class ResponseTimeEntry(BaseModel):
    user_id: int
    display_name: Optional[str] = None
    username: Optional[str] = None
    median_response_seconds: int = 0
    avg_response_seconds: int
    best_response_seconds: int
    rollcall_count: int


# ─── Ghost ────────────────────────────────────────────────────────────────────

class GhostSettingsResponse(BaseModel):
    ghost_tracking_enabled: bool
    absent_limit: int


class ToggleGhostRequest(BaseModel):
    enabled: bool
    admin_user_id: int
    admin_name: str = Field(..., max_length=100)


class SetAbsentLimitRequest(BaseModel):
    limit: int = Field(..., ge=1)
    admin_user_id: int
    admin_name: str = Field(..., max_length=100)


class ClearAbsentRequest(BaseModel):
    admin_user_id: int
    admin_name: str = Field(..., max_length=100)
    target_user_id: Optional[int] = None
    proxy_name: Optional[str] = Field(None, max_length=100)


class ClearAbsentResponse(BaseModel):
    cleared: bool


class GhostLeaderboardEntry(BaseModel):
    name: Optional[str]
    user_id: Optional[int]
    is_proxy: bool
    ghost_count: int


# ─── Settings ─────────────────────────────────────────────────────────────────

class ChatSettingsResponse(BaseModel):
    chat_id: Optional[int] = None
    group_name: Optional[str] = None
    timezone: str
    shh_mode: bool
    admin_rights: bool
    ghost_tracking_enabled: bool
    absent_limit: int


class SetTimezoneRequest(BaseModel):
    timezone: str = Field(..., max_length=64)
    admin_user_id: int
    admin_name: str = Field(..., max_length=100)


class SetShhModeRequest(BaseModel):
    enabled: bool
    admin_user_id: int
    admin_name: str = Field(..., max_length=100)


class SetLimitRequest(BaseModel):
    limit: int = Field(..., ge=0)
    admin_user_id: int
    admin_name: str = Field(..., max_length=100)


class SetLocationRequest(BaseModel):
    location: str = Field(..., max_length=300)
    admin_user_id: int
    admin_name: str = Field(..., max_length=100)


class SetFeeRequest(BaseModel):
    fee: str = Field(..., max_length=100)
    admin_user_id: int
    admin_name: str = Field(..., max_length=100)


class SetTitleRequest(BaseModel):
    title: str = Field(..., max_length=200)
    admin_user_id: int
    admin_name: str = Field(..., max_length=100)


class SetWhenRequest(BaseModel):
    datetime_str: str = Field(
        ...,
        description="'cancel' to clear, or 'DD-MM-YYYY HH:MM' in the rollcall's timezone",
        max_length=40,
    )
    admin_user_id: int
    admin_name: str = Field(..., max_length=100)


class SetReminderRequest(BaseModel):
    hours: Optional[int] = Field(
        None, description="Hours before finalize_date to send reminder. None/null cancels."
    )
    admin_user_id: int
    admin_name: str = Field(..., max_length=100)
