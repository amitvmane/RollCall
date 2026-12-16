"""Stats, ghost, and settings routes."""

from typing import List

from fastapi import APIRouter, Depends, Path, Query, status

from services import ghost as ghost_svc
from services import settings as settings_svc
from services import stats as stats_svc

from api.auth import AuthedToken, require_scope
from api.rollcall_ref import RcRef, by_id, rollcall_ref
from api.schemas.rollcalls import RollcallResponse
from services import rollcalls as rc_svc

from api.schemas.stats import (
    ChatSettingsResponse,
    ClearAbsentRequest,
    ClearAbsentResponse,
    GhostLeaderboardEntry,
    GhostSettingsResponse,
    GroupStatsResponse,
    HistoryEntry,
    LeaderboardEntry,
    PersonalStatsResponse,
    ResponseTimeEntry,
    SetAbsentLimitRequest,
    SetFeeRequest,
    SetLimitRequest,
    SetLocationRequest,
    SetReminderRequest,
    SetShhModeRequest,
    SetTimezoneRequest,
    SetTitleRequest,
    SetWhenRequest,
    ToggleGhostRequest,
)


router = APIRouter()


# ── Stats ─────────────────────────────────────────────────────────────────────

@router.get(
    "/chats/{chat_id}/stats/users/{user_id}",
    response_model=PersonalStatsResponse,
    summary="Personal attendance stats for a real user",
)
async def personal_stats(
    chat_id: int = Path(...),
    user_id: int = Path(...),
    _token: AuthedToken = Depends(require_scope("read")),
) -> PersonalStatsResponse:
    return PersonalStatsResponse(**stats_svc.personal_stats(chat_id, user_id))


@router.get(
    "/chats/{chat_id}/stats/group",
    response_model=GroupStatsResponse,
    summary="Aggregate group attendance stats",
)
async def group_stats(
    chat_id: int = Path(...),
    _token: AuthedToken = Depends(require_scope("read")),
) -> GroupStatsResponse:
    return GroupStatsResponse(**stats_svc.group_stats(chat_id))


@router.get(
    "/chats/{chat_id}/stats/leaderboard",
    response_model=List[LeaderboardEntry],
    summary="Attendance leaderboard",
)
async def leaderboard(
    chat_id: int = Path(...),
    limit: int = Query(10, ge=1, le=100),
    _token: AuthedToken = Depends(require_scope("read")),
) -> List[LeaderboardEntry]:
    lb = stats_svc.leaderboard(chat_id, limit)
    return [LeaderboardEntry(**e) for e in lb["entries"]]


@router.get(
    "/chats/{chat_id}/history",
    response_model=List[HistoryEntry],
    summary="Last N ended rollcalls",
)
async def history(
    chat_id: int = Path(...),
    limit: int = Query(10, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _token: AuthedToken = Depends(require_scope("read")),
) -> List[HistoryEntry]:
    return [HistoryEntry(**e) for e in stats_svc.history(chat_id, limit, offset)]


@router.get(
    "/chats/{chat_id}/stats/response-times",
    response_model=List[ResponseTimeEntry],
    summary="Response-time leaderboard — how quickly each user first votes",
)
async def response_time_leaderboard(
    chat_id: int = Path(...),
    limit: int = Query(10, ge=1, le=50),
    _token: AuthedToken = Depends(require_scope("read")),
) -> List[ResponseTimeEntry]:
    return [ResponseTimeEntry(**e) for e in stats_svc.response_time_stats(chat_id, limit)]


# ── Ghost ─────────────────────────────────────────────────────────────────────

@router.get(
    "/chats/{chat_id}/ghost/settings",
    response_model=GhostSettingsResponse,
    summary="Ghost tracking settings for a chat",
)
async def ghost_settings(
    chat_id: int = Path(...),
    _token: AuthedToken = Depends(require_scope("read")),
) -> GhostSettingsResponse:
    return GhostSettingsResponse(**ghost_svc.get_ghost_settings(chat_id))


@router.put(
    "/chats/{chat_id}/ghost/settings/tracking",
    response_model=GhostSettingsResponse,
    summary="Enable or disable ghost tracking",
)
async def toggle_ghost_tracking(
    body: ToggleGhostRequest,
    chat_id: int = Path(...),
    _token: AuthedToken = Depends(require_scope("admin")),
) -> GhostSettingsResponse:
    return GhostSettingsResponse(
        **ghost_svc.toggle_ghost_tracking(
            chat_id, body.enabled, body.admin_user_id, body.admin_name
        )
    )


@router.put(
    "/chats/{chat_id}/ghost/settings/limit",
    response_model=GhostSettingsResponse,
    summary="Set the ghost absence threshold",
)
async def set_absent_limit(
    body: SetAbsentLimitRequest,
    chat_id: int = Path(...),
    _token: AuthedToken = Depends(require_scope("admin")),
) -> GhostSettingsResponse:
    return GhostSettingsResponse(
        **ghost_svc.set_absent_limit(
            chat_id, body.limit, body.admin_user_id, body.admin_name
        )
    )


@router.post(
    "/chats/{chat_id}/ghost/clear",
    response_model=ClearAbsentResponse,
    status_code=status.HTTP_200_OK,
    summary="Clear ghost count for one user/proxy or all",
)
async def clear_absent(
    body: ClearAbsentRequest,
    chat_id: int = Path(...),
    _token: AuthedToken = Depends(require_scope("admin")),
) -> ClearAbsentResponse:
    return ClearAbsentResponse(
        **ghost_svc.clear_absent(
            chat_id, body.admin_user_id, body.admin_name,
            target_user_id=body.target_user_id,
            proxy_name=body.proxy_name,
        )
    )


@router.get(
    "/chats/{chat_id}/ghost/leaderboard",
    response_model=List[GhostLeaderboardEntry],
    summary="Ghost (no-show) leaderboard",
)
async def ghost_leaderboard(
    chat_id: int = Path(...),
    _token: AuthedToken = Depends(require_scope("read")),
) -> List[GhostLeaderboardEntry]:
    return [GhostLeaderboardEntry(**e) for e in ghost_svc.ghost_leaderboard(chat_id)]


# ── Settings ──────────────────────────────────────────────────────────────────

@router.get(
    "/chats/{chat_id}/settings",
    response_model=ChatSettingsResponse,
    summary="Chat-level settings",
)
async def chat_settings(
    chat_id: int = Path(...),
    _token: AuthedToken = Depends(require_scope("read")),
) -> ChatSettingsResponse:
    return ChatSettingsResponse(**settings_svc.get_chat_settings(chat_id))


@router.put(
    "/chats/{chat_id}/settings/timezone",
    response_model=ChatSettingsResponse,
    summary="Set chat timezone",
)
async def set_timezone(
    body: SetTimezoneRequest,
    chat_id: int = Path(...),
    _token: AuthedToken = Depends(require_scope("admin")),
) -> ChatSettingsResponse:
    settings_svc.set_timezone(chat_id, body.timezone, body.admin_user_id, body.admin_name)
    return ChatSettingsResponse(**settings_svc.get_chat_settings(chat_id))


@router.put(
    "/chats/{chat_id}/settings/shh",
    response_model=ChatSettingsResponse,
    summary="Toggle silent (shh/louder) mode",
)
async def set_shh(
    body: SetShhModeRequest,
    chat_id: int = Path(...),
    _token: AuthedToken = Depends(require_scope("admin")),
) -> ChatSettingsResponse:
    settings_svc.set_shh_mode(chat_id, body.enabled, body.admin_user_id, body.admin_name)
    return ChatSettingsResponse(**settings_svc.get_chat_settings(chat_id))


@by_id(router.put, "/chats/{chat_id}/rollcalls/by-id/{rollcall_id}/settings/limit",
      response_model=RollcallResponse, summary="Set IN-list cap on a rollcall (0 = no cap)")
async def set_limit(
    body: SetLimitRequest,
    _token: AuthedToken = Depends(require_scope("admin")),
    ref: RcRef = Depends(rollcall_ref),
) -> RollcallResponse:
    chat_id = ref.chat_id
    # Serialise with concurrent votes — set_limit rebalances IN↔WAIT, so a
    # vote landing mid-rebalance can be placed against a stale list.
    # CLAUDE.md names set_limit explicitly; only the web route took it.
    from rollcall_manager import manager as _mgr
    async with _mgr.get_chat_write_lock(chat_id):
        # Always rebalance — including limit=0. Clearing the cap used to skip
        # it ("no rebalance needed"), leaving every waiter stranded on a
        # waitlist the panel no longer shows; clearing now promotes them all,
        # exactly as /set_limit 0 does in the chat.
        changed = settings_svc.set_wait_limit(
            chat_id, body.limit, body.admin_user_id, body.admin_name, ref.index_now()
        )
    rc_number = ref.number_now()

    # Every member moved by the change is announced, same as the bot command.
    from api.telegram_mirror import (mirror_panel_to_telegram, send_event_notification,
                                     send_promotion_notification)
    title = changed["rollcall"]["title"]
    if changed["demoted"] and not _mgr.get_shh_mode(chat_id):
        for u in changed["demoted"]:
            await send_event_notification(
                chat_id,
                f"{u['name']} moved from IN to WAITING because limit was set to "
                f"{body.limit} for '{title}' (ID: {rc_number}).",
            )
    await send_promotion_notification(chat_id, changed["promoted"], rc_number)
    await mirror_panel_to_telegram(chat_id, rc_number, rollcall_id=ref.rollcall_id)
    return RollcallResponse(**changed["rollcall"])


@by_id(router.put, "/chats/{chat_id}/rollcalls/by-id/{rollcall_id}/settings/location",
      response_model=RollcallResponse, summary="Set location on a rollcall")
async def set_location(
    body: SetLocationRequest,
    _token: AuthedToken = Depends(require_scope("admin")),
    ref: RcRef = Depends(rollcall_ref),
) -> RollcallResponse:
    chat_id = ref.chat_id
    from rollcall_manager import manager as _mgr
    async with _mgr.get_chat_write_lock(chat_id):   # a rollcall mutation (CLAUDE.md)
        return RollcallResponse(
            **settings_svc.set_location(
                chat_id, body.location, body.admin_user_id, body.admin_name, ref.index_now()
            )
        )


@by_id(router.put, "/chats/{chat_id}/rollcalls/by-id/{rollcall_id}/settings/fee",
      response_model=RollcallResponse, summary="Set event fee on a rollcall")
async def set_fee(
    body: SetFeeRequest,
    _token: AuthedToken = Depends(require_scope("admin")),
    ref: RcRef = Depends(rollcall_ref),
) -> RollcallResponse:
    chat_id = ref.chat_id
    from rollcall_manager import manager as _mgr
    async with _mgr.get_chat_write_lock(chat_id):   # a rollcall mutation (CLAUDE.md)
        return RollcallResponse(
            **settings_svc.set_event_fee(
                chat_id, body.fee, body.admin_user_id, body.admin_name, ref.index_now()
            )
        )


@by_id(router.put, "/chats/{chat_id}/rollcalls/by-id/{rollcall_id}/settings/title",
      response_model=RollcallResponse, summary="Set title on a rollcall")
async def set_title(
    body: SetTitleRequest,
    _token: AuthedToken = Depends(require_scope("admin")),
    ref: RcRef = Depends(rollcall_ref),
) -> RollcallResponse:
    chat_id = ref.chat_id
    from rollcall_manager import manager as _mgr
    async with _mgr.get_chat_write_lock(chat_id):
        return RollcallResponse(
            **rc_svc.set_title(
                chat_id, ref.index_now(), body.title, body.admin_user_id, body.admin_name
            )
        )


@by_id(router.put, "/chats/{chat_id}/rollcalls/by-id/{rollcall_id}/settings/when",
      response_model=RollcallResponse, summary="Set or cancel the finalize date/time for a rollcall")
async def set_when(
    body: SetWhenRequest,
    _token: AuthedToken = Depends(require_scope("admin")),
    ref: RcRef = Depends(rollcall_ref),
) -> RollcallResponse:
    chat_id = ref.chat_id
    from rollcall_manager import manager as _mgr
    async with _mgr.get_chat_write_lock(chat_id):   # a rollcall mutation (CLAUDE.md)
        result = settings_svc.set_rollcall_time(
            chat_id, ref.index_now(), body.datetime_str, body.admin_user_id, body.admin_name
        )
    # The reminder/auto-close loop is started by settings_svc.set_rollcall_time.
    return RollcallResponse(**result["rollcall"])


@by_id(router.put, "/chats/{chat_id}/rollcalls/by-id/{rollcall_id}/settings/reminder",
      response_model=RollcallResponse, summary="Set or cancel the pre-event reminder for a rollcall")
async def set_reminder(
    body: SetReminderRequest,
    _token: AuthedToken = Depends(require_scope("admin")),
    ref: RcRef = Depends(rollcall_ref),
) -> RollcallResponse:
    chat_id = ref.chat_id
    from rollcall_manager import manager as _mgr
    async with _mgr.get_chat_write_lock(chat_id):   # a rollcall mutation (CLAUDE.md)
        result = settings_svc.set_reminder(
            chat_id, ref.index_now(), body.hours, body.admin_user_id, body.admin_name
        )
    return RollcallResponse(**result["rollcall"])
