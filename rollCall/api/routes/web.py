"""
Public web voting routes — no bearer token required.

Per-rollcall token (expires with rollcall):
  GET  /api/v1/web/{token}          → fetch single rollcall state
  POST /api/v1/web/{token}/vote     → submit a vote (in/out/maybe)

Permanent group token (never expires, bookmarkable):
  GET  /api/v1/web/group/{token}    → fetch all active rollcalls for the group

Push notifications:
  GET  /api/v1/web/vapid-public-key              → VAPID public key for browser subscription
  POST /api/v1/web/group/{token}/push-subscribe  → register a push subscription
  POST /api/v1/web/group/{token}/push-unsubscribe → remove a push subscription
  GET  /api/v1/web/group/{token}/manifest.json   → dynamic PWA manifest
"""
import json
import logging
import os
from pathlib import Path as _PathlibPath
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

import db as _db
from api.identity import identity_from_header, require_identity, verify_identity_token
from api.web_admin import check_web_admin_live
from api.telegram_mirror import mirror_panel_to_telegram as _mirror_panel_to_telegram, send_vote_notification as _send_vote_notification, send_event_notification as _send_event_notification, send_promotion_notification as _send_promotion_notification, send_roster_change as _send_roster_change, after_close as _after_close
from services import web as web_svc
from services import stats as stats_svc
from services import presence as presence_svc
from services import push as push_svc
from api.schemas.web import (
    PushSubscribeRequest,
    PushUnsubscribeRequest,
    PushRelinkRequest,
    PushStatusRequest,
    PushStatusResponse,
    ScheduledRollcallCreateResponse,
    ScheduledRollcallItem,
    ScheduledRollcallRequest,
    ScheduledRollcallsResponse,
    VapidPublicKeyResponse,
    WebAdminEntry,
    WebAdminListResponse,
    WebAdminStatusResponse,
    WebSetAdminRoleRequest,
    WebGhostCandidate,
    WebGhostReviewRequest,
    WebGhostReviewResponse,
    WebGhostSession,
    WebGhostSessionsResponse,
    WebEndRollcallRequest,
    WebEndRollcallResponse,
    WebCancelRollcallRequest,
    WebCancelRollcallResponse,
    WebDiscardIdentityRequest,
    WebDiscardIdentityResponse,
    WebDismissSuggestionRequest,
    WebDismissSuggestionResponse,
    WebGroupResponse,
    WebGroupSettingsRequest,
    WebHealthResponse,
    WebRecapResponse,
    WebMemberStatsResponse,
    WebWeatherResponse,
    WebTeamsActionRequest,
    WebTeamsResponse,
    WebGroupStatsResponse,
    WebGuestNamesResponse,
    WebHeartbeatRequest,
    WebIdentityGroupResponse,
    WebIdentityListResponse,
    WebIdentitySuggestionsResponse,
    WebMergeIdentityRequest,
    WebRenameRequest,
    WebRenameResponse,
    WebGuestGamesResponse,
    WebSplitRequest,
    WebSplitResponse,
    WebPresenceResponse,
    WebProxyVoteRequest,
    WebRemoveUserRequest,
    WebMoveUserRequest,
    WebRollcallResponse,
    WebSetScheduleRequest,
    WebStartRollcallRequest,
    WebStandaloneIdentityRequest,
    WebStandaloneIdentityResponse,
    WebStartTemplateRequest,
    WebTemplateResponse,
    WebToggleScheduleRequest,
    WebUndiscardIdentityRequest,
    WebUndiscardIdentityResponse,
    WebUnmergeIdentityRequest,
    WebUnmergeIdentityResponse,
    WebUnstandaloneIdentityRequest,
    WebUnstandaloneIdentityResponse,
    WebUpdateTemplateRequest,
    WebVoteRequest,
    UpcomingRollcall,
)

router = APIRouter()


# ── VAPID / push endpoints ────────────────────────────────────────────────────

@router.get(
    "/web/version",
    summary="The app version /version shows, for the web app's footer",
)
async def web_version() -> dict:
    # Same source as the bot's /version (the entry marked deployed), so the
    # web app and Telegram can never report different versions.
    from version_info import deployed_app_version
    return {"version": deployed_app_version()}


@router.get(
    "/web/vapid-public-key",
    response_model=VapidPublicKeyResponse,
    summary="Return the VAPID public key so browsers can subscribe to push",
)
async def vapid_public_key() -> VapidPublicKeyResponse:
    return VapidPublicKeyResponse(public_key=push_svc.get_public_key())


@router.get(
    "/web/install-qr",
    summary="QR code PNG that opens this app's install sheet on a phone",
    response_class=Response,
    response_model=None,
)
async def install_qr(
    request: Request,
    group: Optional[str] = Query(None, pattern=r"^[A-Za-z0-9_-]{1,64}$"),
) -> Response:
    # Shown in the install sheet on a laptop, where nothing can be installed
    # to a phone — scanning hands the same page over to the phone. Encodes only
    # a URL on this deployment (the pattern keeps `group` a bare token), so it
    # can't be used to mint QR codes pointing anywhere else.
    base = os.environ.get("WEB_BASE_URL", "").rstrip("/") or str(request.base_url).rstrip("/")
    path = f"/web/group/{group}" if group else "/web/"
    from utils.card_gen import qr_url_png
    return Response(
        content=qr_url_png(f"{base}{path}?install=1").getvalue(),
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.post(
    "/web/group/{group_token}/push-subscribe",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Register a web-push subscription for this group",
)
async def push_subscribe(
    body: PushSubscribeRequest,
    group_token: str = Path(...),
) -> None:
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(404, "Invalid group token")
    # Identity comes from the signed token or not at all. An unverified token
    # is treated as an anonymous subscriber rather than rejected: the failure
    # mode for a guest with a stale token should be "no personalisation",
    # not "notifications silently stop working".
    tg_user_id = (
        verify_identity_token(body.id_token, chat_id=int(chat["chat_id"]))
        if body.id_token else None
    )
    try:
        push_svc.subscribe(group_token, body.endpoint, body.keys.p256dh, body.keys.auth,
                           tg_user_id=tg_user_id, guest_name=body.guest_name)
    except push_svc.PushSubscriptionRejected as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post(
    "/web/group/{group_token}/push-unsubscribe",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a web-push subscription",
)
async def push_unsubscribe(
    body: PushUnsubscribeRequest,
    group_token: str = Path(...),
) -> None:
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(404, "Invalid group token")
    # Scoped to the group whose page this request came from. Unauthenticated
    # is deliberate — a browser that has revoked its push permission should be
    # able to clean up without a valid login — but that makes the group token
    # the only bound on what it can cancel, so it has to reach the WHERE
    # clause. It previously deleted by endpoint alone, which let any group's
    # public link unsubscribe an endpoint belonging to a different group.
    push_svc.unsubscribe(body.endpoint, group_token)


@router.post(
    "/web/group/{group_token}/push-status",
    summary="Whether this browser gets this group's notifications",
)
async def push_status(
    body: PushStatusRequest,
    group_token: str = Path(...),
) -> PushStatusResponse:
    # A browser holds ONE push subscription however many groups it follows,
    # so "the browser has a subscription" no longer means "this group's bell
    # is on". Each group page asks. Unauthenticated like unsubscribe: the
    # endpoint is an unguessable URL only that browser knows, and the answer
    # is a single bit about that browser.
    if not _db.get_chat_by_group_web_token(group_token):
        raise HTTPException(404, "Invalid group token")
    return PushStatusResponse(subscribed=_db.is_push_subscribed(body.endpoint, group_token))


@router.post(
    "/web/push-relink",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Attach a verified identity to every group this browser follows",
)
async def push_relink(
    body: PushRelinkRequest,
    id_token: Optional[str] = Depends(identity_from_header),
) -> None:
    # Sign-in happens on one group's page; the bell may be on in several.
    # Without this only the current group's row learnt who the device belongs
    # to, and per-member pushes (promotion, reminders, dues) from the others
    # could never reach it.
    tg_user_id = require_identity(id_token)
    _db.link_push_endpoint(body.endpoint, tg_user_id)


_STATIC_MANIFEST = _PathlibPath(__file__).resolve().parent.parent / "web" / "manifest.json"


@router.get(
    "/web/group/{group_token}/manifest.json",
    summary="Dynamic PWA manifest for this group",
    include_in_schema=False,
    # Raw Response (JSON manifest bytes), not a serialisable model — see the
    # same note on get_group_qrcode in routes/groups.py. include_in_schema=False
    # is not enough on its own: FastAPI still builds the response field.
    response_model=None,
)
async def group_manifest(
    group_token: str = Path(...),
) -> Response:
    chat = _db.get_chat_by_group_web_token(group_token)
    group_name = (chat or {}).get("group_name") or "RollCall"
    web_base = os.environ.get("WEB_BASE_URL", "").rstrip("/")
    start_url = f"{web_base}/web/group/{group_token}" if web_base else f"/web/group/{group_token}"
    # Built from the static manifest so the two can't drift: this route used
    # to carry its own copy of every field, and icon/scope fixes landed in one
    # and not the other. Only the group-specific fields differ.
    manifest = json.loads(_STATIC_MANIFEST.read_text())
    manifest.update({
        "name": f"RollCall — {group_name}",
        "description": f"Vote on rollcalls for {group_name}",
        "start_url": start_url,
    })
    return Response(
        content=json.dumps(manifest),
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-store"},
    )


# ── Group endpoint (permanent) ────────────────────────────────────────────────

@router.post(
    "/web/group/{group_token}/heartbeat",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Record viewer heartbeat (no auth) — increments view count on first visit",
)
async def web_group_heartbeat(
    request: Request,
    body: WebHeartbeatRequest,
    group_token: str = Path(..., description="Permanent group token"),
    id_token: Optional[str] = Depends(identity_from_header),
) -> None:
    # The view counter is keyed on the caller's address, not on body.session_id.
    # It increments a number that is persistent and shown on the group page,
    # and this route is unauthenticated — so gating it on a value the client
    # chooses meant anyone could POST fresh UUIDs and move that number at will.
    # session_id still drives the live "viewers now" count, where a per-tab id
    # is exactly what's wanted and nothing durable is at stake.
    #
    # uvicorn runs with proxy_headers=True, so request.client is the real
    # visitor rather than the proxy (see TRUSTED_PROXY_IPS).
    #
    # Real groups only. The presence dicts are keyed on group_token and the
    # view gate holds each (token, visitor) for 12 h, so accepting any string
    # let an unauthenticated caller grow server memory with made-up tokens —
    # rate-limited per IP, but not bounded by it. One indexed lookup bounds
    # the keys to groups that exist.
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(404, "Invalid group token")
    viewer_key = request.client.host if request.client else None
    if presence_svc.heartbeat(group_token, body.session_id, viewer_key=viewer_key):
        _db.increment_group_view_count(group_token)
    # Usage stats: which surface this page session runs in (services/app_usage).
    from services import app_usage
    chat_id = int(chat["chat_id"])

    def _viewer():   # only for a session's first heartbeat — not every 30s
        try:
            uid = verify_identity_token(id_token, chat_id=chat_id) if id_token else None
        except Exception:
            uid = None
        return app_usage.viewer_key(uid, viewer_key)
    app_usage.record_open(chat_id, body.surface, _viewer, body.session_id)


@router.get(
    "/web/group/{group_token}/presence",
    response_model=WebPresenceResponse,
    summary="Active viewers now + total views (no auth)",
)
async def web_group_presence(
    group_token: str = Path(..., description="Permanent group token"),
) -> WebPresenceResponse:
    # The lists' fingerprint rides on this poll (no extra request): an open
    # page reloads when a vote lands from Telegram, the API or another tab.
    rev = ""
    try:
        chat = _db.get_chat_by_group_web_token(group_token)
        if chat:
            from services import sync as sync_svc
            rev = sync_svc.chat_rev(int(chat["chat_id"]))
    except Exception:
        logging.exception("chat_rev failed")
    return WebPresenceResponse(
        active_now=presence_svc.active_count(group_token),
        total_views=_db.get_group_view_count(group_token),
        rev=rev,
    )


@router.get(
    "/web/group/{group_token}/stats",
    response_model=WebGroupStatsResponse,
    summary="Get stats for a group via permanent token (no auth required)",
)
async def get_web_group_stats(
    group_token: str = Path(..., description="Permanent group token"),
    name: Optional[str] = Query(None, description="Guest (proxy) name for guest stats; real members need X-Identity-Token"),
    id_token: Optional[str] = Depends(identity_from_header),
) -> WebGroupStatsResponse:
    # Resolve the requesting identity from a signed token only — never from a
    # raw user_id so callers cannot supply an arbitrary Telegram id and read
    # another member's personal stats (IDOR).
    chat = _db.get_chat_by_group_web_token(group_token)
    user_id = (
        verify_identity_token(id_token, chat_id=int(chat["chat_id"]) if chat else None)
        if id_token else None
    )
    data = stats_svc.web_group_stats(group_token, lookup_name=name, lookup_user_id=user_id)
    if chat:
        # App owner only (services/app_usage.can_see) — not group admins.
        from services import app_usage
        if app_usage.can_see(user_id):
            data["app_usage"] = app_usage.summary(int(chat["chat_id"]))
    return WebGroupStatsResponse(**data)


@router.get(
    "/web/group/{group_token}/review",
    summary="A year or month in review — the text the group gets on the 1st",
    include_in_schema=False,
)
async def get_web_group_review(
    group_token: str = Path(..., description="Permanent group token"),
    year: int = Query(..., ge=2000, le=2100),
    month: Optional[int] = Query(None, ge=1, le=12),
) -> dict:
    # Same audience as the group's Stats tab (the group link): group-level
    # numbers only, the same text /stats year|month and the 1 Jan post show.
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Group not found")
    from services import review as review_svc
    chat_id = int(chat["chat_id"])
    today = review_svc.today(chat_id)
    if (year, month or 1) > (today.year, today.month):
        raise HTTPException(status_code=400, detail="That's in the future.")
    r = (review_svc.month_review(chat_id, year, month, now=today) if month
         else review_svc.year_review(chat_id, year, now=today))
    label = f"{year}-{month:02d}" if month else str(year)
    name = chat.get("group_name") or "This group"
    return {"year": year, "month": month,
            "text": review_svc.text(r, name) or f"No completed games in {label} yet."}


@router.get(
    "/web/release",
    summary="The live release: version number and its notes (what /version shows)",
    include_in_schema=False,
)
async def web_release() -> dict:
    # Public, like /version in any group: release notes carry nothing private.
    from services import release_notes
    return release_notes.web_payload()


@router.get(
    "/web/app-build",
    summary="The version of the web page's own files; an open app compares it with its own",
    include_in_schema=False,
)
async def web_app_build(response: Response) -> dict:
    from api import asset_version
    response.headers["Cache-Control"] = "no-store"
    return {"build": asset_version.app_build()}


@router.get(
    "/web/owner/app-usage",
    summary="App owner only: how every group uses the app outside the chat",
    include_in_schema=False,
)
async def owner_app_usage(id_token: Optional[str] = Depends(identity_from_header)) -> dict:
    # A global sign-in only (no chat-bound /weblogin token), and only the
    # app owner (config.ADMINS) — services/app_usage.can_see.
    from services import app_usage
    uid = require_identity(id_token)
    if not app_usage.can_see(uid):
        raise HTTPException(status_code=403, detail="Only the app owner can see this.")
    return app_usage.owner_report()


# ── Tag-post GIFs (app owner only — services/tag_gifs) ─────────────────────

class _OwnerGifAdd(BaseModel):
    url: str
    label: str = ""


class _OwnerGifOn(BaseModel):
    on: bool


def _gif_owner(id_token) -> int:
    from services import tag_gifs
    uid = require_identity(id_token)
    if not tag_gifs.is_owner(uid):
        raise HTTPException(status_code=403, detail="Only the app owner can change the GIFs.")
    return uid


def _gif_view(e: dict) -> dict:
    from services import tag_gifs
    url = e["ref"] if tag_gifs.is_url(e["ref"]) else None
    return {"id": e["id"], "name": tag_gifs.name(e), "url": url, "on": bool(e.get("on"))}


@router.get("/web/owner/gifs", include_in_schema=False)
async def owner_gifs(id_token: Optional[str] = Depends(identity_from_header)) -> dict:
    from services import tag_gifs
    _gif_owner(id_token)
    return {"gifs": [_gif_view(e) for e in tag_gifs.listing()]}


@router.post("/web/owner/gifs", include_in_schema=False)
async def owner_gif_add(body: _OwnerGifAdd, id_token: Optional[str] = Depends(identity_from_header)) -> dict:
    """Add a GIF by https link. Telegram is asked to show it to the owner
    first (in their chat with the bot): a link it can't use is never added —
    it would only turn every group's post back into text."""
    from services import tag_gifs
    from exceptions import incorrectParameter
    uid = _gif_owner(id_token)
    ref = tag_gifs.check_ref(body.url)
    if not tag_gifs.is_url(ref):
        raise incorrectParameter("Paste an https:// link to the GIF (or send the GIF to the bot in Telegram).")
    try:
        from bot_state import bot
        await bot.send_animation(uid, ref, caption="👁 Added from the web page — this is how it will look.")
    except Exception as exc:
        raise incorrectParameter(tag_gifs.preview_failed_reason(exc))
    return _gif_view(tag_gifs.add(ref, body.label, uid))


@router.post("/web/owner/gifs/{gif_id}/on", include_in_schema=False)
async def owner_gif_on(gif_id: int, body: _OwnerGifOn,
                       id_token: Optional[str] = Depends(identity_from_header)) -> dict:
    from services import tag_gifs
    _gif_owner(id_token)
    return _gif_view(tag_gifs.set_on(gif_id, body.on))


@router.delete("/web/owner/gifs/{gif_id}", include_in_schema=False)
async def owner_gif_remove(gif_id: int, id_token: Optional[str] = Depends(identity_from_header)) -> dict:
    from services import tag_gifs
    _gif_owner(id_token)
    return _gif_view(tag_gifs.remove(gif_id))


@router.get(
    "/web/group/{group_token}",
    response_model=WebGroupResponse,
    summary="Get all active rollcalls for a group via permanent token",
)
async def get_web_group(
    group_token: str = Path(..., description="Permanent group token"),
) -> WebGroupResponse:
    data = web_svc.get_rollcalls_by_group_token(group_token)
    return WebGroupResponse(**data)


# ── Web admin endpoints ───────────────────────────────────────────────────────

@router.get(
    "/web/group/{group_token}/admin-status",
    response_model=WebAdminStatusResponse,
    summary="Check whether a verified Telegram user is a web admin for this group",
)
async def web_admin_status(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> WebAdminStatusResponse:
    # Identity must be proven by a signed token; a raw user id can't grant
    # admin status because the server never trusts it.
    chat = _db.get_chat_by_group_web_token(group_token)
    tg_user_id = verify_identity_token(id_token, chat_id=int(chat["chat_id"]) if chat else None)
    if not chat or not tg_user_id:
        # Both of these used to return a bare False, indistinguishable in the
        # logs from a legitimate "you are not an admin" — so an expired token
        # looked exactly like a permissions decision. Name which one it was.
        logging.info(
            "[web-admin] admin-status DENY before check: token_present=%s"
            " token_valid=%s group_token_known=%s",
            bool(id_token), bool(tg_user_id), bool(chat),
        )
        return WebAdminStatusResponse(is_admin=False, signed_in=bool(tg_user_id) or not chat)
    chat_id = int(chat["chat_id"])
    return WebAdminStatusResponse(is_admin=await check_web_admin_live(chat_id, tg_user_id))


@router.patch(
    "/web/group/{group_token}/settings",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Update group settings (requires web-admin identity)",
)
async def update_group_settings(
    body: WebGroupSettingsRequest,
    group_token: str = Path(...),
) -> None:
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Invalid group token")
    chat_id = int(chat["chat_id"])
    actor_user_id = require_identity(body.id_token, detail="Verify with Telegram first.", chat_id=chat_id)
    if not await check_web_admin_live(chat_id, actor_user_id):
        raise HTTPException(status_code=403, detail="You are not a web admin for this group.")
    # Who counts as an admin is the one setting a web admin alone can't
    # change. In an open group every member is a web admin, and /set_admins
    # and /unset_admins have always required a real Telegram admin — without
    # the same bar here, any member could lock the group down from the web
    # page. Checked before anything is applied, so a refused request changes
    # nothing. Fails closed if Telegram can't be asked.
    if body.admin_rights is not None:
        from functions import is_telegram_chat_admin
        if not await is_telegram_chat_admin(chat_id, actor_user_id):
            raise HTTPException(
                status_code=403,
                detail="Only a Telegram admin of this group can change the admin-only setting.",
            )
    if body.shh_mode is not None:
        from rollcall_manager import manager as _mgr
        from services.vote_digest import clear_bundling
        _mgr.set_shh_mode(chat_id, body.shh_mode)
        clear_bundling(chat_id)
        actor_name = "(web admin)"
        try:
            from db import get_member_display_info as _gmi
            info = _gmi(chat_id, actor_user_id)
            if info:
                actor_name = info.get("first_name") or actor_name
        except Exception:
            pass
        _icon = "🔇" if body.shh_mode else "🔔"
        _desc = "enabled — per-vote messages suppressed" if body.shh_mode else "disabled — per-vote messages active"
        await _send_event_notification(
            chat_id,
            f"{_icon} Silent mode {_desc} (by {actor_name}, via web)",
        )

    if body.timezone is not None:
        actor_name = await _actor_display_name(chat_id, actor_user_id)
        from services import settings as settings_svc
        settings_svc.set_timezone(chat_id, body.timezone, actor_user_id, actor_name)
        await _send_event_notification(
            chat_id,
            f"🕐 Timezone set to {body.timezone} (by {actor_name}, via web)",
        )

    if body.vote_notices is not None:
        actor_name = await _actor_display_name(chat_id, actor_user_id)
        from services import vote_digest as digest_svc
        from exceptions import incorrectParameter as _bad
        try:
            m = digest_svc.set_mode(chat_id, body.vote_notices, body.vote_digest_hours,
                                    actor_user_id, actor_name)
        except _bad as e:
            raise HTTPException(status_code=422, detail=str(e))
        _desc = {"each": "🔔 Vote notices: one message per vote",
                 "silent": "🔇 Vote notices: silent",
                 "bundled": f"📦 Vote notices: bundled every {m['hours']}h"}[m["mode"]]
        await _send_event_notification(chat_id, f"{_desc} (by {actor_name}, via web)")

    if body.weather_alerts is not None:
        actor_name = await _actor_display_name(chat_id, actor_user_id)
        from services import weather as weather_svc
        weather_svc.set_alerts(chat_id, body.weather_alerts, actor_user_id, actor_name)
        await _send_event_notification(
            chat_id,
            f"🌦 Weather alerts {'on' if body.weather_alerts else 'off'} (by {actor_name}, via web)",
        )

    if body.late_tagging is not None:
        actor_name = await _actor_display_name(chat_id, actor_user_id)
        from services import late_arrivals as late_svc
        late_svc.set_tagging(chat_id, body.late_tagging, actor_user_id, actor_name)
        await _send_event_notification(
            chat_id,
            f"⏰ Late tags {'on' if body.late_tagging else 'off'} (by {actor_name}, via web)",
        )

    if body.buzz_mute_after is not None:
        actor_name = await _actor_display_name(chat_id, actor_user_id)
        from services import buzz_mute
        buzz_mute.set_threshold(chat_id, body.buzz_mute_after, actor_user_id, actor_name)

    if body.join_approval is not None:
        actor_name = await _actor_display_name(chat_id, actor_user_id)
        _db.update_chat_settings(chat_id, join_approval=1 if body.join_approval else 0)
        _db.log_admin_action(chat_id, actor_user_id, actor_name, "set_join_approval",
                             target_name="on" if body.join_approval else "off")
        await _send_event_notification(
            chat_id, f"🚪 Joining from the web link {'now needs admin approval' if body.join_approval else 'is open'}"
                     f" (by {actor_name}, via web)")

    if body.sport is not None:
        actor_name = await _actor_display_name(chat_id, actor_user_id)
        from services import lineup as lineup_svc
        from rollcall_manager import manager as _mgr
        async with _mgr.get_chat_write_lock(chat_id):
            new_sport = lineup_svc.set_sport(chat_id, body.sport, actor_user_id, actor_name)
            if new_sport:
                lineup_svc.autofill_open(chat_id, actor_name)
        await _send_event_notification(
            chat_id, (f"{lineup_svc.SPORTS[new_sport]['emoji']} Sport set to {lineup_svc.SPORTS[new_sport]['label']}"
                      + (" — each player in the teams gets a role (WK, BAT, AR, BOWL)"
                         if lineup_svc.kind(new_sport) == "roles" else "")
                      if new_sport else "Sport off — teams are plain lists") + f" (by {actor_name}, via web)")
        _refresh_all_sheets_later(chat_id)

    if body.activity is not None:
        actor_name = await _actor_display_name(chat_id, actor_user_id)
        from services import lineup as lineup_svc
        from rollcall_manager import manager as _mgr
        async with _mgr.get_chat_write_lock(chat_id):
            res = lineup_svc.set_activity(chat_id, body.activity, actor_user_id, actor_name)
            if lineup_svc.ACTIVITIES[res["activity"]]["sport"]:
                lineup_svc.autofill_open(chat_id, actor_name)
        await _send_event_notification(
            chat_id, f"{lineup_svc.activity_note(res['activity'])} (by {actor_name}, via web)")
        if res["teams_changed"]:      # show or hide the ⚽ Teams button on open panels
            for number in range(1, len(_mgr.get_rollcalls(chat_id)) + 1):
                await _mirror_panel_to_telegram(chat_id, number)
        _refresh_all_sheets_later(chat_id)

    if body.teams_enabled is not None:
        actor_name = await _actor_display_name(chat_id, actor_user_id)
        from services import teams as teams_svc
        teams_svc.set_enabled(chat_id, body.teams_enabled, actor_user_id, actor_name)
        await _send_event_notification(
            chat_id,
            f"⚽ Teams {'on' if body.teams_enabled else 'off'} (by {actor_name}, via web)",
        )
        # Show or hide the ⚽ Teams button on panels already in the chat.
        from rollcall_manager import manager as _mgr
        for number in range(1, len(_mgr.get_rollcalls(chat_id)) + 1):
            await _mirror_panel_to_telegram(chat_id, number)
        _refresh_all_sheets_later(chat_id)   # off: sheets in the chat lose their buttons

    # These three mirror what the admin console's bearer-token-gated PATCH
    # already does via the same settings_svc.update_group_settings — no
    # chat announcement for any of them there either, just an audit log
    # entry (log_admin_action), so this stays consistent rather than
    # inventing new behavior for the web path specifically.
    if body.admin_rights is not None or body.ghost_tracking_enabled is not None or body.absent_limit is not None:
        actor_name = await _actor_display_name(chat_id, actor_user_id)
        from services import settings as settings_svc
        settings_svc.update_group_settings(
            chat_id, actor_user_id, actor_name,
            admin_rights=body.admin_rights,
            ghost_tracking_enabled=body.ghost_tracking_enabled,
            absent_limit=body.absent_limit,
        )


def _refresh_all_sheets_later(chat_id: int) -> None:
    """What the group plays changed: team sheets already in the chat redraw
    (edited in place) — in the background, so paced edits don't hold the page."""
    from identity_space import is_local_chat
    if is_local_chat(chat_id):
        return
    from handlers.teams import refresh_all_sheets
    from utils.tasks import spawn
    spawn(refresh_all_sheets(chat_id))


@router.post(
    "/web/group/{group_token}/start-rollcall",
    response_model=WebRollcallResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Start a rollcall via web (requires web-admin identity)",
)
async def web_start_rollcall(
    body: WebStartRollcallRequest,
    group_token: str = Path(...),
) -> WebRollcallResponse:
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Invalid group token")

    # Resolve the actor from the signed identity token — never from a
    # client-supplied user id — before checking web-admin rights.
    actor_user_id = require_identity(
        body.id_token, detail="Verify with Telegram before starting a rollcall.", chat_id=int(chat["chat_id"])
    )

    chat_id = int(chat["chat_id"])
    if not await check_web_admin_live(chat_id, actor_user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not a web admin for this group. Run /weblink in Telegram first.",
        )

    if bool(body.event_day) != bool(body.event_time):
        raise HTTPException(status_code=422, detail="event_day and event_time must be set together (or both left unset).")

    actor_name = await _actor_display_name(chat_id, actor_user_id)

    # Optional — same fields, saved as a reusable template alongside starting
    # the rollcall. Independent of the start itself: if this fails, the
    # rollcall still starts (the template is a convenience, not a
    # precondition), so it's best-effort and doesn't hold the write lock.
    #
    # The NAME is checked first, though, and outside that best-effort: an
    # existing template would otherwise be silently rewritten (see
    # check_new_template_name), and the swallow below would leave the admin
    # believing it was saved. incorrectParameter maps to a 422 globally,
    # before anything has started.
    if body.save_as_template:
        from services import templates as tmpl_svc
        tmpl_svc.check_new_template_name(chat_id, body.save_as_template)
        try:
            tmpl_svc.upsert_template(
                chat_id=chat_id, name=body.save_as_template,
                admin_user_id=actor_user_id, admin_name=actor_name,
                title=body.title, location=body.location, fee=body.fee,
                limit=body.limit, event_day=body.event_day, event_time=body.event_time,
            )
        except Exception:
            logging.warning(
                "[web_start_rollcall] save_as_template failed chat=%s name=%s",
                chat_id, body.save_as_template, exc_info=True,
            )

    from services import rollcalls as rc_svc
    from services.web import _serialize_web_rollcall
    from rollcall_manager import manager as _mgr
    async with _mgr.get_chat_write_lock(chat_id):
        result = await rc_svc.start_rollcall(
            chat_id=chat_id,
            title=body.title,
            started_by_user_id=actor_user_id,
            started_by_name=actor_name,
            location=body.location,
            fee=body.fee,
            limit=body.limit,
            event_day=body.event_day,
            event_time=body.event_time,
            finalize_at=body.finalize_at,
        )
    rc = _mgr.get_rollcall(chat_id, result["rc_index"])
    if rc is None:
        raise HTTPException(status_code=500, detail="Rollcall created but could not be retrieved")

    # Post the panel into the Telegram group so a web-started rollcall is
    # visible and votable there too (best-effort — see helper).
    await _mirror_panel_to_telegram(chat_id, result["rc_index"] + 1, force_new=True)

    return WebRollcallResponse(**_serialize_web_rollcall(rc))


def _current_rc_index(mgr, chat_id: int, rollcall_num: int, rollcall_id: Optional[int]) -> int:
    """0-based index of the rollcall an end/cancel request means. Call it
    INSIDE the chat write lock — the answer is only true while that is held.

    rollcall_num is the tab position the page showed, and positions shift:
    /erc, /xrc or another admin's web action on #1 renumbers #2 to #1. A page
    loaded before that, still showing the old numbering, would end or cancel
    the WRONG rollcall — the one action here with no undo. When the page also
    sends rollcall_id (the db id it was rendered from), this finds where that
    rollcall is NOW, or refuses if it has closed; the Telegram panel's cancel
    path already re-resolves by db id the same way.

    rollcall_id is optional so a page cached from before this still works,
    with the old positional behaviour.
    """
    if rollcall_id is None:
        return rollcall_num - 1
    from services.common import find_rollcall_index
    idx = find_rollcall_index(chat_id, rollcall_id, mgr)
    if idx is not None:
        return idx
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="That rollcall is no longer open — someone else may have ended or "
               "cancelled it. Refresh to see the current list.",
    )


@router.post(
    "/web/group/{group_token}/end-rollcall",
    status_code=status.HTTP_200_OK,
    response_model=WebEndRollcallResponse,
    summary="End a rollcall via web (requires web-admin identity)",
)
async def web_end_rollcall(
    body: WebEndRollcallRequest,
    group_token: str = Path(...),
) -> WebEndRollcallResponse:
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Invalid group token")

    actor_user_id = require_identity(
        body.id_token, detail="Verify with Telegram before ending a rollcall.", chat_id=int(chat["chat_id"])
    )

    chat_id = int(chat["chat_id"])
    if not await check_web_admin_live(chat_id, actor_user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not a web admin for this group.",
        )

    from handlers.lifecycle import _close_panel_bookkeeping
    from services import rollcalls as rc_svc
    from rollcall_manager import manager as _mgr

    actor_name = await _actor_display_name(chat_id, actor_user_id)
    async with _mgr.get_chat_write_lock(chat_id):
        rc_index = _current_rc_index(_mgr, chat_id, body.rollcall_num, body.rollcall_id)
        result = await rc_svc.end_rollcall(
            chat_id=chat_id,
            rc_number=rc_index,
            ended_by_user_id=actor_user_id,
            ended_by_name=actor_name,
        )
        retired = _close_panel_bookkeeping(chat_id, result["rc_number_ended_1based"], result, result.get("rc_db_id"))

    title = result["ended"].get("title") or "Rollcall"
    # Mirroring the panel alone doesn't say WHO ended it — the bot-driven
    # paths (/erc, the panel button) always post that as the finish-list
    # header, and a web-triggered end must not be the one silent exception.
    await _send_event_notification(chat_id, f"🏁 '{title}' ended by {actor_name} (via web).")
    await _after_close(chat_id, result, retired)

    return WebEndRollcallResponse(ended=result["rc_number_ended_1based"])


@router.post(
    "/web/group/{group_token}/cancel-rollcall",
    status_code=status.HTTP_200_OK,
    response_model=WebCancelRollcallResponse,
    summary="Cancel a rollcall via web — no stats recorded (requires web-admin identity)",
)
async def web_cancel_rollcall(
    body: WebCancelRollcallRequest,
    group_token: str = Path(...),
) -> WebCancelRollcallResponse:
    """Web parity for /xrc — same service call, same append-only is_cancelled
    semantics (excluded from attendance rate/streaks, no ghost tracking)."""
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Invalid group token")

    actor_user_id = require_identity(
        body.id_token, detail="Verify with Telegram before cancelling a rollcall.", chat_id=int(chat["chat_id"])
    )

    chat_id = int(chat["chat_id"])
    if not await check_web_admin_live(chat_id, actor_user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not a web admin for this group.",
        )

    from handlers.lifecycle import _close_panel_bookkeeping
    from services import rollcalls as rc_svc
    from rollcall_manager import manager as _mgr

    actor_name = await _actor_display_name(chat_id, actor_user_id)
    async with _mgr.get_chat_write_lock(chat_id):
        rc_index = _current_rc_index(_mgr, chat_id, body.rollcall_num, body.rollcall_id)
        result = await rc_svc.cancel_rollcall(
            chat_id=chat_id,
            rc_number=rc_index,
            cancelled_by_user_id=actor_user_id,
            cancelled_by_name=actor_name,
            reason=body.reason,
        )
        retired = _close_panel_bookkeeping(chat_id, result["rc_number_ended_1based"], result,
                                           (result.get("cancelled") or {}).get("id"))

    rc_num_cancelled = result["rc_number_ended_1based"]
    title = result["cancelled"].get("title") or "Rollcall"
    reason_part = f" — {body.reason}" if body.reason else ""
    await _send_event_notification(
        chat_id, f"❌ '{title}' cancelled by {actor_name} (via web){reason_part}. No attendance recorded."
    )
    await _after_close(chat_id, result, retired)

    return WebCancelRollcallResponse(cancelled=rc_num_cancelled)


@router.post(
    "/web/group/{group_token}/proxy-vote",
    response_model=WebRollcallResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Cast a proxy vote for a non-Telegram member (requires web-admin identity)",
)
async def web_proxy_vote(
    body: WebProxyVoteRequest,
    group_token: str = Path(...),
) -> WebRollcallResponse:
    """Web parity for /sif /sof /smf — a verified web admin votes on behalf
    of a member who isn't on Telegram (guest, +1, etc.)."""
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Invalid group token")

    actor_user_id = require_identity(
        body.id_token, detail="Verify with Telegram before casting proxy votes.", chat_id=int(chat["chat_id"])
    )

    chat_id = int(chat["chat_id"])
    if not await check_web_admin_live(chat_id, actor_user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not a web admin for this group.",
        )

    actor_name = "(web admin)"
    try:
        info = _db.get_member_display_info(chat_id, actor_user_id)
        if info:
            actor_name = info.get("first_name") or actor_name
    except Exception:
        pass

    from services import proxy as proxy_svc
    common = dict(
        chat_id=chat_id,
        admin_user_id=actor_user_id,
        admin_name=actor_name,
        proxy_name=body.proxy_name,
        comment=body.comment,
        rc_number=body.rollcall_num - 1,
        # By db id when the page sent it (resolved inside the service's
        # lock, 409 if closed) — the tab number shifts when an earlier
        # rollcall closes. rollcall_num stays for pages cached before this.
        rollcall_id=body.rollcall_id,
        allow_member=True,          # a verified web admin (checked above)
    )
    if body.vote == "in":
        proxy_result = await proxy_svc.set_in_for(**common)
    elif body.vote == "out":
        proxy_result = await proxy_svc.set_out_for(**common)
    else:
        proxy_result = await proxy_svc.set_maybe_for(**common)
    rc_num = proxy_result.get("rc_number_1based") or body.rollcall_num
    from services import app_usage
    app_usage.record_web_vote(chat_id, body.surface, app_usage.viewer_key(actor_user_id, None))

    # The recorded name (a member's for "@user", else the group's spelling),
    # never the typed text — "@ravi" in a group message pings Ravi.
    await _send_vote_notification(chat_id, proxy_result.get("display_name") or body.proxy_name, body.vote,
                                  proxy_result)
    promoted = proxy_result.get("promoted") if isinstance(proxy_result, dict) else None
    await _send_promotion_notification(
        chat_id, [promoted] if promoted else [], rc_num, body.rollcall_id
    )
    await _mirror_panel_to_telegram(chat_id, rc_num, rollcall_id=body.rollcall_id)

    from rollcall_manager import manager as _mgr
    from services.web import _serialize_web_rollcall
    rc = _rollcall_now(chat_id, body.rollcall_id, rc_num)
    if rc is None:
        raise HTTPException(status_code=404, detail="Rollcall not found after vote")
    return WebRollcallResponse(**_serialize_web_rollcall(rc))


def _rollcall_now(chat_id: int, rollcall_id, rc_num: int):
    """The rollcall an action changed, for the page's reply: by id when the
    page sent one (a number goes stale if another rollcall closed meanwhile,
    and the reply showed THAT rollcall's list under this tab), else by number."""
    from rollcall_manager import manager as _mgr
    if rollcall_id is not None:
        return next((r for r in _mgr.get_rollcalls(chat_id) or [] if r.id == rollcall_id), None)
    return _mgr.get_rollcall(chat_id, rc_num - 1)


def _web_target_id(body):
    """Exact member key for a web remove/move: the Telegram id of a real
    member, or the exact proxy name. None (old cached pages) falls back to
    matching `name`, which can't address a display label like "Ravi (@ravi)"
    or tell two username-less namesakes apart."""
    if body.user_id is not None:
        return body.user_id
    if body.is_proxy:
        return body.name
    return None


@router.post(
    "/web/group/{group_token}/rollcalls/remove-user",
    response_model=WebRollcallResponse,
    summary="Remove a user from a rollcall (requires web-admin identity)",
)
async def web_remove_user(
    body: WebRemoveUserRequest,
    group_token: str = Path(...),
) -> WebRollcallResponse:
    """Web parity for the admin console's Rollcalls-tab remove action —
    same services.admin function, same write-lock discipline, just gated
    by identity token + check_web_admin_live instead of a bearer token."""
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Invalid group token")

    actor_user_id = require_identity(
        body.id_token, detail="Verify with Telegram before managing voters.", chat_id=int(chat["chat_id"])
    )

    chat_id = int(chat["chat_id"])
    if not await check_web_admin_live(chat_id, actor_user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not a web admin for this group.",
        )

    actor_name = await _actor_display_name(chat_id, actor_user_id)

    from services import admin as admin_svc
    from rollcall_manager import manager as _mgr
    async with _mgr.get_chat_write_lock(chat_id):
        del_result = admin_svc.delete_user_from_rollcall(
            chat_id=chat_id,
            rc_number=body.rollcall_num - 1,
            name=body.name,
            admin_user_id=actor_user_id,
            admin_name=actor_name,
            rollcall_id=body.rollcall_id,
            user_id=_web_target_id(body),
        )
    rc_num = del_result.get("rc_number_1based") or body.rollcall_num
    await _send_roster_change(chat_id, f"🗑 {del_result['deleted']} removed from "
                                       f"'{del_result['rollcall']['title']}' by {actor_name} (via web)")
    await _send_promotion_notification(
        chat_id, del_result.get("promoted") or [], rc_num, body.rollcall_id
    )
    await _mirror_panel_to_telegram(chat_id, rc_num, rollcall_id=body.rollcall_id)

    from services.web import _serialize_web_rollcall
    rc = _rollcall_now(chat_id, body.rollcall_id, rc_num)
    if rc is None:
        raise HTTPException(status_code=404, detail="Rollcall not found after removing user")
    return WebRollcallResponse(**_serialize_web_rollcall(rc))


@router.post(
    "/web/group/{group_token}/rollcalls/move-user",
    response_model=WebRollcallResponse,
    summary="Move a user to a different status list (requires web-admin identity)",
)
async def web_move_user(
    body: WebMoveUserRequest,
    group_token: str = Path(...),
) -> WebRollcallResponse:
    """Web parity for the admin console's Rollcalls-tab move action."""
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Invalid group token")

    actor_user_id = require_identity(
        body.id_token, detail="Verify with Telegram before managing voters.", chat_id=int(chat["chat_id"])
    )

    chat_id = int(chat["chat_id"])
    if not await check_web_admin_live(chat_id, actor_user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not a web admin for this group.",
        )

    actor_name = await _actor_display_name(chat_id, actor_user_id)

    from services import admin as admin_svc
    from rollcall_manager import manager as _mgr
    async with _mgr.get_chat_write_lock(chat_id):
        move_result = admin_svc.set_user_status(
            chat_id=chat_id,
            rc_number=body.rollcall_num - 1,
            name=body.name,
            new_status=body.new_status,
            admin_user_id=actor_user_id,
            admin_name=actor_name,
            rollcall_id=body.rollcall_id,
            user_id=_web_target_id(body),
        )
    rc_num = move_result.get("rc_number_1based") or body.rollcall_num
    await _send_roster_change(chat_id, f"🔄 {move_result['moved']} → {move_result['to_status'].upper()} for "
                                       f"'{move_result['rollcall']['title']}' by {actor_name} (via web)")
    await _send_promotion_notification(
        chat_id, move_result.get("promoted") or [], rc_num, body.rollcall_id
    )
    await _mirror_panel_to_telegram(chat_id, rc_num, rollcall_id=body.rollcall_id)

    from services.web import _serialize_web_rollcall
    rc = _rollcall_now(chat_id, body.rollcall_id, rc_num)
    if rc is None:
        raise HTTPException(status_code=404, detail="Rollcall not found after moving user")
    return WebRollcallResponse(**_serialize_web_rollcall(rc))


# ── Recurring template schedules ─────────────────────────────────────────────
# Self-serve (id_token + is_web_admin), unlike /admin/'s bearer-API-token
# routes in api/routes/templates.py which need out-of-band `make token` —
# a real bottleneck for any group admin who isn't the server operator. Any
# web admin (auto-registered by running /weblink in their group) can edit
# their own group's recurring schedules here without ever touching the
# server. Wraps the same services.templates functions the /schedule_template
# Telegram command and the token-gated REST routes already call.

async def _require_web_admin(group_token: str, id_token: str) -> tuple[int, int]:
    """Resolve + admin-check in one place for the schedule-editor routes.
    Returns (chat_id, actor_user_id). Raises 404/401/403 as appropriate."""
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Invalid group token")
    chat_id = int(chat["chat_id"])
    actor_user_id = require_identity(id_token, detail="Verify with Telegram first.", chat_id=chat_id)
    if not await check_web_admin_live(chat_id, actor_user_id):
        raise HTTPException(status_code=403, detail="You are not a web admin for this group.")
    return chat_id, actor_user_id


async def _actor_display_name(chat_id: int, actor_user_id: int) -> str:
    try:
        info = _db.get_member_display_info(chat_id, actor_user_id)
        if info:
            return info.get("first_name") or "(web admin)"
    except Exception:
        pass
    return "(web admin)"


@router.get(
    "/web/group/{group_token}/templates",
    response_model=list[WebTemplateResponse],
    summary="List templates with schedule status (requires web-admin identity)",
)
async def web_list_templates(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> list[WebTemplateResponse]:
    chat_id, _ = await _require_web_admin(group_token, id_token)
    from services import templates as tmpl_svc
    return [WebTemplateResponse(**t) for t in tmpl_svc.list_templates(chat_id)]


@router.put(
    "/web/group/{group_token}/templates/{name}/schedule",
    response_model=WebTemplateResponse,
    summary="Set a template's recurring auto-start schedule (requires web-admin identity)",
)
async def web_set_template_schedule(
    body: WebSetScheduleRequest,
    group_token: str = Path(...),
    name: str = Path(...),
) -> WebTemplateResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)

    from services import templates as tmpl_svc
    result = tmpl_svc.set_schedule(
        chat_id=chat_id, name=name,
        admin_user_id=actor_user_id, admin_name=actor_name,
        recurrence_type=body.recurrence_type,
        schedule_day=body.schedule_day,
        schedule_time=body.schedule_time,
        monthly_day=body.monthly_day,
        expires_at=body.expires_at,
    )
    tmpl = tmpl_svc.get_one_template(chat_id, name)

    recurrence_label = {"daily": "daily", "weekly": "weekly", "biweekly": "every 2 weeks", "monthly": "monthly"}.get(
        body.recurrence_type, body.recurrence_type)
    if body.recurrence_type == "monthly":
        when = f"day {body.monthly_day} of each month at {body.schedule_time}"
    elif body.recurrence_type == "daily":
        when = f"every day at {body.schedule_time}"
    else:
        when = f"{(body.schedule_day or '').capitalize()} {body.schedule_time} ({recurrence_label})"
    await _send_event_notification(
        chat_id, f"🗓 Schedule updated for '{name}' (via web): opens {when}, "
                 f"until {result.get('schedule_expires_at')}."
    )
    return WebTemplateResponse(**{**tmpl, **result})


@router.post(
    "/web/group/{group_token}/templates/{name}/schedule/enable",
    response_model=WebTemplateResponse,
    summary="Re-enable a template's schedule (requires web-admin identity)",
)
async def web_enable_template_schedule(
    body: WebToggleScheduleRequest,
    group_token: str = Path(...),
    name: str = Path(...),
) -> WebTemplateResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)
    from services import templates as tmpl_svc
    tmpl_svc.enable_schedule(chat_id, name, actor_user_id, actor_name)
    tmpl = tmpl_svc.get_one_template(chat_id, name)
    await _send_event_notification(chat_id, f"🟢 Schedule enabled for '{name}' (via web).")
    return WebTemplateResponse(**tmpl)


@router.post(
    "/web/group/{group_token}/templates/{name}/schedule/disable",
    response_model=WebTemplateResponse,
    summary="Disable a template's schedule (requires web-admin identity)",
)
async def web_disable_template_schedule(
    body: WebToggleScheduleRequest,
    group_token: str = Path(...),
    name: str = Path(...),
) -> WebTemplateResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)
    from services import templates as tmpl_svc
    tmpl_svc.disable_schedule(chat_id, name, actor_user_id, actor_name)
    tmpl = tmpl_svc.get_one_template(chat_id, name)
    await _send_event_notification(chat_id, f"🔴 Schedule disabled for '{name}' (via web).")
    return WebTemplateResponse(**tmpl)


@router.put(
    "/web/group/{group_token}/templates/{name}",
    response_model=WebTemplateResponse,
    summary="Edit a template's content — title/location/fee/limit/event day+time (requires web-admin identity)",
)
async def web_update_template(
    body: WebUpdateTemplateRequest,
    group_token: str = Path(...),
    name: str = Path(...),
) -> WebTemplateResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)
    from services import templates as tmpl_svc
    # Reserved for /schedule_once's internal one-off templates (see
    # services/templates.py's module note) — those are deleted the moment
    # they fire, so a human-typed template that happened to share the
    # prefix would silently vanish out from under them. Only guarded on
    # CREATE: an existing row (however it got its name) must stay editable.
    if _db.get_template(chat_id, name) is None and tmpl_svc.is_reserved_once_template_name(name):
        raise HTTPException(
            status_code=422,
            detail=f"Template names can't start with '{tmpl_svc.ONCE_TEMPLATE_PREFIX}' — that prefix is reserved.",
        )
    # This route always receives the whole form, not a sparse patch — unlike
    # the token-gated REST API's real partial-update contract, a blank field
    # here means "clear it", not "leave unchanged". upsert_template's None
    # means preserve, so translate the web form's None (blank) into "" (its
    # explicit-clear signal); limit=0 is upsert_template's clear signal for
    # the cap and passes through as-is (the schema already forbids a
    # meaningless real 0-limit).
    tmpl = tmpl_svc.upsert_template(
        chat_id=chat_id, name=name,
        admin_user_id=actor_user_id, admin_name=actor_name,
        title=body.title if body.title is not None else "",
        location=body.location if body.location is not None else "",
        fee=body.fee if body.fee is not None else "",
        limit=body.limit,
        event_day=body.event_day if body.event_day is not None else "",
        event_time=body.event_time if body.event_time is not None else "",
        offset_days=body.offset_days, offset_hours=body.offset_hours, offset_minutes=body.offset_minutes,
    )
    await _send_event_notification(chat_id, f"✏️ Template '{name}' updated (via web).")
    return WebTemplateResponse(**tmpl)


@router.post(
    "/web/group/{group_token}/templates/{name}/start",
    response_model=WebRollcallResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Start a rollcall from a template right now (requires web-admin identity)",
)
async def web_start_template(
    body: WebStartTemplateRequest,
    group_token: str = Path(...),
    name: str = Path(...),
) -> WebRollcallResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)
    from services import templates as tmpl_svc
    from services.web import _serialize_web_rollcall
    from rollcall_manager import manager as _mgr

    # Creates a new rollcall — serialize with /erc and other concurrent
    # chat-state mutations per CLAUDE.md's "Chat mutations" rule.
    async with _mgr.get_chat_write_lock(chat_id):
        result = await tmpl_svc.start_template(
            chat_id=chat_id, name=name,
            admin_user_id=actor_user_id, admin_name=actor_name,
            extra_title=body.extra_title,
        )
    rc = _mgr.get_rollcall(chat_id, result["rc_index"])
    if rc is None:
        raise HTTPException(status_code=500, detail="Rollcall created but could not be retrieved")

    # Same visibility as any other rollcall start — post the panel into the
    # Telegram group so it's votable there too, not just on the web.
    await _mirror_panel_to_telegram(chat_id, result["rc_index"] + 1, force_new=True)
    return WebRollcallResponse(**_serialize_web_rollcall(rc))


@router.delete(
    "/web/group/{group_token}/templates/{name}",
    summary="Delete a template (requires web-admin identity)",
)
async def web_delete_template(
    body: WebToggleScheduleRequest,
    group_token: str = Path(...),
    name: str = Path(...),
) -> dict:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)
    from services import templates as tmpl_svc
    result = tmpl_svc.delete_one_template(chat_id, name, actor_user_id, actor_name)
    await _send_event_notification(chat_id, f"🗑 Template '{name}' deleted (via web).")
    return result


# ── Identity merge ────────────────────────────────────────────────────────────
# Fold a fragmented proxy-name identity (an admin repeatedly /sif-ing the same
# physically-present regular instead of having them vote themselves — often
# under several differently-spelled names) into one real user or another
# proxy, so stats/dues/ghost-tracking treat the aliases as one person. See
# services/identity.py for the full design (alias/link table resolved at read
# time, never rewrites history — unmerge is just deleting the link row).

@router.get(
    "/web/group/{group_token}/guest-names",
    response_model=WebGuestNamesResponse,
    summary="Names added before as guests, for Add someone (requires web-admin identity)",
)
async def web_guest_names(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> WebGuestNamesResponse:
    # Admin-only like the proxy vote it feeds: the list is every guest
    # name the group has used.
    chat_id, _ = await _require_web_admin(group_token, id_token)
    from services import identity as identity_svc
    return WebGuestNamesResponse(guests=identity_svc.guest_names(chat_id))


@router.get(
    "/web/group/{group_token}/identities",
    response_model=WebIdentityListResponse,
    summary="List all mergeable identities + current groupings (requires web-admin identity)",
)
async def web_list_identities(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> WebIdentityListResponse:
    chat_id, _ = await _require_web_admin(group_token, id_token)
    from services import identity as identity_svc
    return WebIdentityListResponse(
        identities=identity_svc.list_all_identities(chat_id),
        groups=identity_svc.list_identity_groups(chat_id),
        discarded=identity_svc.list_discarded(chat_id),
        standalone=identity_svc.list_standalone(chat_id),
    )


@router.get(
    "/web/group/{group_token}/identities/suggestions",
    response_model=WebIdentitySuggestionsResponse,
    summary="Fuzzy-match possible duplicate identities (requires web-admin identity)",
)
async def web_list_identity_suggestions(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> WebIdentitySuggestionsResponse:
    chat_id, _ = await _require_web_admin(group_token, id_token)
    from services import identity as identity_svc
    suggestions = identity_svc.list_suggestions(chat_id)
    queue = identity_svc.review_queue(chat_id, suggestions)
    return WebIdentitySuggestionsResponse(
        suggestions=suggestions, pending_names=queue["pending"],
        no_match_names=queue["no_match"], pending_count=len(queue["pending"]))


@router.post(
    "/web/group/{group_token}/identities/merge",
    response_model=WebIdentityGroupResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Merge an alias proxy name into a canonical identity (requires web-admin identity)",
)
async def web_merge_identity(
    body: WebMergeIdentityRequest,
    group_token: str = Path(...),
) -> WebIdentityGroupResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)
    from services import identity as identity_svc
    group = identity_svc.link_identities(
        chat_id, body.alias_proxy_name,
        canonical_user_id=body.canonical_user_id,
        canonical_proxy_name=body.canonical_proxy_name,
        admin_user_id=actor_user_id, admin_name=actor_name,
    )
    target = group.get("proxy_name") or group.get("user_id")
    # Deliberately NOT announced in the group: a merge is admin-side identity
    # housekeeping, not a chat event members can act on. The durable record is
    # db.log_admin_action("identity_merge") written inside link_identities,
    # plus this server log line.
    logging.info("[identity] merge chat=%s alias=%r -> %r by=%s",
                 chat_id, body.alias_proxy_name, target, actor_user_id)
    return WebIdentityGroupResponse(**group)


@router.post(
    "/web/group/{group_token}/identities/rename",
    response_model=WebRenameResponse,
    summary="Rename a member or guest in this group (requires web-admin identity)",
)
async def web_rename_identity(
    body: WebRenameRequest,
    group_token: str = Path(...),
) -> WebRenameResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)
    from services import rename as rename_svc
    return WebRenameResponse(**await rename_svc.rename(
        chat_id, body.new_name, user_id=body.user_id, guest=body.guest,
        admin_user_id=actor_user_id, admin_name=actor_name))


@router.get(
    "/web/group/{group_token}/identities/games",
    response_model=WebGuestGamesResponse,
    summary="One guest's games, to pick those that were someone else's (requires web-admin identity)",
)
async def web_guest_games(
    guest: str = Query(..., max_length=64),
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> WebGuestGamesResponse:
    chat_id, _ = await _require_web_admin(group_token, id_token)
    from services import rename as rename_svc
    return WebGuestGamesResponse(**rename_svc.games(chat_id, guest))


@router.post(
    "/web/group/{group_token}/identities/split",
    response_model=WebSplitResponse,
    summary="One guest name was two people: give the picked games to the other (requires web-admin identity)",
)
async def web_split_guest(
    body: WebSplitRequest,
    group_token: str = Path(...),
) -> WebSplitResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)
    from services import rename as rename_svc
    return WebSplitResponse(**await rename_svc.split(
        chat_id, body.guest, body.other, body.rollcall_ids,
        admin_user_id=actor_user_id, admin_name=actor_name))


@router.post(
    "/web/group/{group_token}/identities/unmerge",
    response_model=WebUnmergeIdentityResponse,
    summary="Undo a merge for one alias (requires web-admin identity)",
)
async def web_unmerge_identity(
    body: WebUnmergeIdentityRequest,
    group_token: str = Path(...),
) -> WebUnmergeIdentityResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)
    from services import identity as identity_svc
    result = identity_svc.unmerge_identity(chat_id, body.alias_proxy_name,
                                            admin_user_id=actor_user_id, admin_name=actor_name)
    if result["unmerged"]:
        # Same reasoning as the merge route above — audit log only, no group post.
        logging.info("[identity] unmerge chat=%s alias=%r by=%s",
                     chat_id, body.alias_proxy_name, actor_user_id)
    return WebUnmergeIdentityResponse(**result)


@router.post(
    "/web/group/{group_token}/identities/suggestions/dismiss",
    response_model=WebDismissSuggestionResponse,
    summary="Dismiss a possible-duplicate suggestion (requires web-admin identity)",
)
async def web_dismiss_identity_suggestion(
    body: WebDismissSuggestionRequest,
    group_token: str = Path(...),
) -> WebDismissSuggestionResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)
    from services import identity as identity_svc
    identity_svc.dismiss_suggestion(
        chat_id, body.alias_proxy_name,
        candidate_user_id=body.candidate_user_id, candidate_proxy_name=body.candidate_proxy_name,
        admin_user_id=actor_user_id, admin_name=actor_name,
    )
    return WebDismissSuggestionResponse(dismissed=True)


@router.post(
    "/web/group/{group_token}/identities/discard",
    response_model=WebDiscardIdentityResponse,
    summary="Mark an invalid/garbage proxy name so it stops appearing in suggestions (requires web-admin identity)",
)
async def web_discard_identity(
    body: WebDiscardIdentityRequest,
    group_token: str = Path(...),
) -> WebDiscardIdentityResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)
    from services import identity as identity_svc
    identity_svc.discard_identity(chat_id, body.alias_proxy_name,
                                   admin_user_id=actor_user_id, admin_name=actor_name)
    return WebDiscardIdentityResponse(discarded=True)


@router.post(
    "/web/group/{group_token}/identities/undiscard",
    response_model=WebUndiscardIdentityResponse,
    summary="Restore a previously-discarded proxy name (requires web-admin identity)",
)
async def web_undiscard_identity(
    body: WebUndiscardIdentityRequest,
    group_token: str = Path(...),
) -> WebUndiscardIdentityResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)
    from services import identity as identity_svc
    result = identity_svc.undiscard_identity(chat_id, body.alias_proxy_name,
                                              admin_user_id=actor_user_id, admin_name=actor_name)
    return WebUndiscardIdentityResponse(**result)


@router.post(
    "/web/group/{group_token}/identities/standalone",
    response_model=WebStandaloneIdentityResponse,
    summary="Confirm a proxy name is a real person with no Telegram account (requires web-admin identity)",
)
async def web_standalone_identity(
    body: WebStandaloneIdentityRequest,
    group_token: str = Path(...),
) -> WebStandaloneIdentityResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)
    from services import identity as identity_svc
    identity_svc.mark_standalone(chat_id, body.alias_proxy_name,
                                  admin_user_id=actor_user_id, admin_name=actor_name)
    # Admin-side housekeeping, same as merge — audit log only, no group post.
    logging.info("[identity] standalone chat=%s name=%r by=%s",
                 chat_id, body.alias_proxy_name, actor_user_id)
    return WebStandaloneIdentityResponse(standalone=True)


@router.post(
    "/web/group/{group_token}/identities/unstandalone",
    response_model=WebUnstandaloneIdentityResponse,
    summary="Put a standalone name back in the merge review queue (requires web-admin identity)",
)
async def web_unstandalone_identity(
    body: WebUnstandaloneIdentityRequest,
    group_token: str = Path(...),
) -> WebUnstandaloneIdentityResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)
    from services import identity as identity_svc
    result = identity_svc.unmark_standalone(chat_id, body.alias_proxy_name,
                                             admin_user_id=actor_user_id, admin_name=actor_name)
    return WebUnstandaloneIdentityResponse(**result)


# ── Scheduled rollcalls ───────────────────────────────────────────────────────

@router.post(
    "/web/group/{group_token}/scheduled-rollcalls",
    status_code=status.HTTP_201_CREATED,
    response_model=ScheduledRollcallCreateResponse,
    summary="Schedule a one-shot rollcall to auto-start at a future time (admin only)",
)
async def create_scheduled_rollcall(
    body: ScheduledRollcallRequest,
    group_token: str = Path(...),
) -> ScheduledRollcallCreateResponse:
    """Schedule a one-off rollcall — the web counterpart to the Telegram
    /schedule_once command, both calling services.templates.schedule_once
    so "does this leave a template behind" answers the same way on either
    surface, not just similarly.

    body.title is the rollcall's real DISPLAY title now, not a pre-existing
    template name to look up — the caller no longer creates a template
    first. Historical rows from before this (or from the Telegram command)
    still repurpose scheduled_rollcalls.title to hold a template name; that
    is exactly what schedule_once still does internally, so the firing
    logic and the GET list route below need no changes.
    """
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Invalid group token")
    chat_id = int(chat["chat_id"])
    actor_user_id = require_identity(body.id_token, detail="Verify with Telegram first.", chat_id=chat_id)
    if not await check_web_admin_live(chat_id, actor_user_id):
        raise HTTPException(status_code=403, detail="You are not a web admin for this group.")

    # Basic ISO datetime validation
    # Stored in the one format the scheduler compares as text — "…+05:30" or
    # milliseconds compared wrong and opened the game hours off.
    from services.templates import utc_iso
    fire_at = utc_iso(body.scheduled_at)
    if fire_at is None:
        raise HTTPException(status_code=422, detail="scheduled_at must be ISO 8601 datetime (e.g. 2026-07-01T09:00:00Z)")

    actor_name = "(web admin)"
    try:
        from db import get_member_display_info as _gmi
        info = _gmi(chat_id, actor_user_id)
        if info:
            actor_name = info.get("first_name") or actor_name
    except Exception:
        pass

    # incorrectParameter (bad event_day/event_time, a reserved
    # save_as_template name) is left to propagate -- api/main.py's global
    # handler already maps it to 422 for every route, so catching it here
    # too would just be a second copy of a mapping that already exists once.
    from services import templates as _tmpl_svc
    result = _tmpl_svc.schedule_once(
        chat_id,
        fire_at_iso=fire_at,
        title=body.title,
        admin_user_id=actor_user_id, admin_name=actor_name,
        limit=body.limit, location=body.location, fee=body.fee,
        event_day=body.event_day, event_time=body.event_time,
        offset_days=body.offset_days, offset_hours=body.offset_hours,
        offset_minutes=body.offset_minutes,
        save_as_template=body.save_as_template,
    )

    # Non-blocking event log so the group knows a rollcall was scheduled via
    # web. body.title is always the real display title now (schedule_once
    # saves it as the template's own title), so no lookup is needed here —
    # unlike the historical/Telegram-created rows the GET route below still
    # resolves by repurposed name.
    from functions import format_iso_utc_local
    _dt_label = format_iso_utc_local(fire_at, chat.get("timezone") or "Asia/Kolkata")
    await _send_event_notification(
        chat_id,
        f"📅 Rollcall scheduled: \"{body.title}\" at {_dt_label} (by {actor_name}, via web)",
    )

    return ScheduledRollcallCreateResponse(
        id=result["id"], title=body.title, scheduled_at=fire_at,
        template_name=result["template_name"], persistent=result["persistent"],
    )


@router.get(
    "/web/group/{group_token}/scheduled-rollcalls",
    response_model=ScheduledRollcallsResponse,
    summary="List upcoming scheduled rollcalls for a group (admin only)",
)
async def list_scheduled_rollcalls(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> ScheduledRollcallsResponse:
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Invalid group token")
    chat_id = int(chat["chat_id"])
    actor_user_id = require_identity(id_token, detail="Verify with Telegram first.", chat_id=chat_id)
    if not await check_web_admin_live(chat_id, actor_user_id):
        raise HTTPException(status_code=403, detail="You are not a web admin for this group.")
    from services import templates as tmpl_svc
    items = [ScheduledRollcallItem(**r) for r in tmpl_svc.list_pending_once(chat_id)]
    return ScheduledRollcallsResponse(items=items)


@router.delete(
    "/web/group/{group_token}/scheduled-rollcalls/{item_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Cancel a pending scheduled rollcall (admin only)",
)
async def delete_scheduled_rollcall(
    group_token: str = Path(...),
    item_id: int = Path(..., ge=1),
    id_token: Optional[str] = Depends(identity_from_header),
) -> None:
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Invalid group token")
    chat_id = int(chat["chat_id"])
    actor_user_id = require_identity(id_token, detail="Verify with Telegram first.", chat_id=chat_id)
    if not await check_web_admin_live(chat_id, actor_user_id):
        raise HTTPException(status_code=403, detail="You are not a web admin for this group.")

    from services import templates as _tmpl_svc
    cancelled = _tmpl_svc.cancel_pending_once(chat_id, item_id)
    if cancelled is None:
        raise HTTPException(status_code=404, detail="Scheduled rollcall not found or already fired.")

    # Non-blocking event log so the group knows the scheduled rollcall was cancelled
    await _send_event_notification(
        chat_id, f'🗑 Scheduled rollcall "{cancelled["display_title"]}" cancelled (via web)')


# ── Web login token issuance (admin → member) ────────────────────────────────

class _MemberListItem(BaseModel):
    first_name: Optional[str] = None
    username: Optional[str] = None


class _MemberListResponse(BaseModel):
    members: list[_MemberListItem]


@router.get(
    "/web/group/{group_token}/members",
    response_model=_MemberListResponse,
    summary="List real Telegram members for the login-link picker (requires web-admin identity)",
)
async def list_members_for_weblogin(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> _MemberListResponse:
    chat_id, _ = await _require_web_admin(group_token, id_token)
    members = _db.get_active_members(chat_id)
    return _MemberListResponse(members=[
        _MemberListItem(first_name=m.get("first_name"), username=m.get("username"))
        for m in members
    ])


class _WebloginRequest(BaseModel):
    id_token: str
    member_name: str = ""
    # Exact: two members can share a first name, and a login link must never
    # be a guess between them. The page always sends it.
    user_id: Optional[int] = None


class _WebloginResponse(BaseModel):
    login_url: str
    member_name: str
    expires_in_days: int = 7


@router.post(
    "/web/group/{group_token}/issue-weblogin",
    response_model=_WebloginResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Admin issues a single-use login URL for a group member",
)
async def issue_weblogin(
    body: _WebloginRequest,
    group_token: str = Path(...),
) -> _WebloginResponse:
    import uuid
    from datetime import datetime, timedelta, timezone

    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Invalid group token")

    chat_id = int(chat["chat_id"])
    actor_user_id = require_identity(body.id_token, detail="Verify with Telegram first.", chat_id=chat_id)
    if not await check_web_admin_live(chat_id, actor_user_id):
        raise HTTPException(status_code=403, detail="You are not a web admin for this group.")
    # Web-admin alone is not enough: in an open group (no /set_admins) every
    # member who ran /weblink holds a cached grant, and the link minted here
    # signs someone in as another member of this group. Same bar as the
    # /weblogin command — a live, real Telegram admin; fails closed.
    from functions import is_telegram_chat_admin
    if not await is_telegram_chat_admin(chat_id, actor_user_id):
        raise HTTPException(
            status_code=403,
            detail="Only a Telegram admin of this group can issue login links.",
        )

    # Resolve member name against chat_members
    needle = body.member_name.strip().lstrip("@").lower()
    if not needle and body.user_id is None:
        raise HTTPException(status_code=400, detail="member_name is required")
    members = _db.get_active_members(chat_id)
    if body.user_id is not None:
        matched = [m for m in members if m["user_id"] == body.user_id]
    else:
        matched = [
            m for m in members
            if (m.get("first_name") or "").lower() == needle
            or (m.get("username") or "").lower() == needle
        ]
    if not matched:
        raise HTTPException(
            status_code=404,
            detail=f"No member '{body.member_name or body.user_id}' found in this group's history. They must have voted at least once.",
        )
    if len(matched) > 1:
        names = ", ".join(m.get("first_name") or m.get("username") or str(m["user_id"]) for m in matched)
        raise HTTPException(status_code=409, detail=f"Ambiguous name — multiple matches: {names}")

    member = matched[0]
    tg_user_id = member["user_id"]
    display_name = member.get("first_name") or (f"@{member['username']}" if member.get("username") else str(tg_user_id))

    # Lookup actor name for audit
    actor_info = _db.get_member_display_info(chat_id, actor_user_id)
    actor_name = (actor_info.get("first_name") if actor_info else None) or "web admin"

    token = uuid.uuid4().hex
    expires_at = datetime.now(timezone.utc) + timedelta(days=7)
    _db.create_web_direct_login_token(
        token=token,
        chat_id=chat_id,
        tg_user_id=tg_user_id,
        tg_name=display_name,
        created_by_uid=actor_user_id,
        created_by_name=actor_name,
        expires_at=expires_at,
    )

    base = os.environ.get("WEB_BASE_URL", "").rstrip("/")
    login_url = f"{base}/api/v1/auth/weblogin/{token}" if base else f"/api/v1/auth/weblogin/{token}"

    return _WebloginResponse(login_url=login_url, member_name=display_name)


# ── Per-rollcall endpoints (expire with rollcall) ────────────────────────────

@router.get(
    "/web/{token}",
    response_model=WebRollcallResponse,
    summary="Get rollcall state via magic-link token",
)
async def get_web_rollcall(
    token: str = Path(..., description="Per-rollcall magic-link token"),
) -> WebRollcallResponse:
    data = web_svc.get_rollcall_by_token(token)
    return WebRollcallResponse(**data)


@router.post(
    "/web/{token}/vote",
    response_model=WebRollcallResponse,
    status_code=status.HTTP_200_OK,
    summary="Submit a vote via magic-link token",
)
async def vote_web(
    request: Request,
    body: WebVoteRequest,
    token: str = Path(..., description="Per-rollcall magic-link token"),
    x_human_pass: Optional[str] = Header(None, alias="X-Human-Pass"),
) -> WebRollcallResponse:
    # Only attribute a vote to a real Telegram account when the caller proves
    # that identity with a signed token. Otherwise it's a name-only proxy entry,
    # so nobody can forge another member's attendance via the magic link.
    loc = web_svc.locate_rollcall(token)
    verified_user_id = verify_identity_token(body.id_token, chat_id=loc[0] if loc else None)
    if not verified_user_id:
        # A guest vote posts a typed name into the Telegram group, with no
        # sign-in behind it — the one write here a script could spam.
        from api.routes.human import check_human
        check_human(x_human_pass)
    data = await web_svc.vote_by_token(
        token, body.name, body.vote,
        tg_user_id=verified_user_id, comment=body.comment,
        username=body.username or None,
    )

    promoted = data.pop("promoted", [])
    replaced = data.pop("replaced_guest", None)
    voter_name = data.pop("voter_name", None) or body.name
    voter_status = data.pop("voter_status", None) or body.vote
    changed = data.pop("changed", True)
    note_only = data.pop("note_only", False)
    if loc and changed:
        # Same rule as the all-votes count: a repeat that changed nothing
        # isn't a vote, or the web's share would read high.
        from services import app_usage
        app_usage.record_web_vote(loc[0], body.surface, app_usage.viewer_key(
            verified_user_id, request.client.host if request.client else None))

    # Reflect the web vote in the Telegram group — notification so the vote is
    # visible in chat history, then panel update so the list stays current.
    loc = web_svc.locate_rollcall(token)
    if loc:
        if replaced:
            from rollcall_manager import manager as _mgr
            if not _mgr.get_shh_mode(loc[0]):
                await _send_event_notification(
                    loc[0],
                    f"🔁 Guest entry '{replaced['name']}' removed — replaced by "
                    "their verified Telegram vote (via 🌐 web).",
                )
        if changed:
            await _send_vote_notification(
                loc[0], voter_name, "in" if voter_status == "waitlist" else voter_status,
                {"action": "waitlisted" if voter_status == "waitlist" else "added", "note_only": note_only,
                 "user": {"comment": body.comment}})
        await _send_promotion_notification(loc[0], promoted, loc[1], data.get("rollcall_id"))
        await _mirror_panel_to_telegram(loc[0], loc[1], rollcall_id=data.get("rollcall_id"))

    return WebRollcallResponse(**data)


# ── Ghost review ─────────────────────────────────────────────────────────────
# The after-game "who ghosted?" prompt only ever existed in Telegram. An admin
# who runs the group from the web page had no way to answer it — which matters
# because answering is what FORGIVES everyone who did turn up, so leaving it
# unanswered slowly makes the reconfirm prompt follow people around. Same
# service the bot prompt calls, so the two can't disagree about the rules.

@router.get(
    "/web/group/{group_token}/ghost/sessions",
    response_model=WebGhostSessionsResponse,
    summary="Ended rollcalls still waiting for a no-show review (requires web-admin identity)",
)
async def web_ghost_sessions(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
    days: int = Query(30, ge=1, le=365),
) -> WebGhostSessionsResponse:
    chat_id, _ = await _require_web_admin(group_token, id_token or "")

    from services import ghost as ghost_svc
    sessions = []
    for row in _db.get_unprocessed_rollcalls(chat_id, days=days):
        rc_id = int(row["id"])
        already = ghost_svc.recorded(rc_id)
        cands = [
            WebGhostCandidate(
                user_id=c.get("user_id"),
                proxy_name=c.get("proxy_name"),
                name=(c.get("proxy_name") or c.get("first_name")
                      or c.get("username") or str(c.get("user_id"))),
                was_out=bool(c.get("was_out")),
                recorded=(c.get("proxy_name") if c.get("proxy_name") is not None
                          else c.get("user_id")) in already,
            )
            for c in ghost_svc.candidates(rc_id)
        ]
        sessions.append(WebGhostSession(
            rollcall_id=rc_id,
            title=row.get("title") or "Untitled",
            ended_at=str(row.get("ended_at")) if row.get("ended_at") else None,
            candidates=cands,
        ))

    from rollcall_manager import manager as _mgr
    return WebGhostSessionsResponse(
        ghost_tracking_enabled=bool(_mgr.get_ghost_tracking_enabled(chat_id)),
        autoforgive_days=int(os.environ.get("GHOST_AUTOFORGIVE_DAYS", "7") or 0),
        sessions=sessions,
    )


@router.post(
    "/web/group/{group_token}/ghost/review",
    response_model=WebGhostReviewResponse,
    summary="Record a session's no-shows and forgive everyone else (requires web-admin identity)",
)
async def web_ghost_review(
    body: WebGhostReviewRequest,
    group_token: str = Path(...),
) -> WebGhostReviewResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)

    selected = set(body.ghost_user_ids) | {str(n) for n in body.ghost_proxy_names}

    from services import ghost as ghost_svc
    from services import late_arrivals as late_svc
    from rollcall_manager import manager as _mgr
    # Reviewing rewrites attendance counters and streaks; serialise it with
    # votes and /erc the same way every other mutating web route does.
    async with _mgr.get_chat_write_lock(chat_id):
        # The rollcall must belong to THIS group and still be open for review —
        # without this an admin of any group could post another group's rollcall
        # id and rewrite its attendance. Checked inside the lock: two admins
        # pressing Done together must not forgive everyone twice.
        pending = {int(r["id"]) for r in _db.get_unprocessed_rollcalls(chat_id, days=365)}
        if body.rollcall_id not in pending:
            raise HTTPException(
                status_code=404,
                detail="That session isn't waiting for review — it may already have been reviewed.",
            )
        # Late marks only for people on the IN list, never also a no-show — the
        # same rules as the Telegram review (handlers/ghost.py).
        in_users = _db.get_rollcall_in_users(body.rollcall_id)
        in_ids = {u["user_id"] for u in in_users if u.get("user_id") is not None}
        in_names = {u["proxy_name"] for u in in_users if u.get("proxy_name") is not None}
        no_show = selected | ghost_svc.recorded(body.rollcall_id)
        late_ids = [u for u in dict.fromkeys(body.late_user_ids) if u in in_ids and u not in no_show]
        late_names = [n for n in dict.fromkeys(body.late_proxy_names) if n in in_names and n not in no_show]
        result = ghost_svc.review_session(chat_id, body.rollcall_id, selected)
        for uid in late_ids:
            late_svc.set_late(chat_id, body.rollcall_id, user_id=uid, late=True, marked_by=actor_user_id)
        for name in late_names:
            late_svc.set_late(chat_id, body.rollcall_id, proxy_name=name, late=True, marked_by=actor_user_id)
    result["late"] = len(late_ids) + len(late_names)
    # The opt-in tag post, after the review is saved (outside the lock).
    from handlers.ghost import _post_late_tags
    await _post_late_tags(chat_id, body.rollcall_id,
                          set(body.ghost_user_ids) | set(body.ghost_proxy_names))
    result.pop("ghost_ids", None)

    actor_name = await _actor_display_name(chat_id, actor_user_id)
    _db.log_admin_action(
        chat_id, actor_user_id, actor_name, "ghost_review",
        target_name=f"{result['ghosts']} ghost(s)",
        rollcall_id=body.rollcall_id,
        details=f"forgave {result['forgiven']}",
    )
    return WebGhostReviewResponse(**result)


# ── Web-admin roles ──────────────────────────────────────────────────────────
# Roles exist so a group can eventually run off its own admin list instead of
# asking Telegram. They are visible here before that switch is possible on
# purpose: ownership has to be established while Telegram is still the
# authority, because afterwards nobody would have standing to grant it.

@router.get(
    "/web/group/{group_token}/admins",
    response_model=WebAdminListResponse,
    summary="Who administers this group, and with what role (requires web-admin identity)",
)
async def web_list_admins(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> WebAdminListResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, id_token or "")
    from services import admin as admin_svc
    rows = admin_svc.list_admins(chat_id)
    return WebAdminListResponse(
        admin_source=admin_svc.get_admin_source(chat_id),
        you_are_owner=any(r["tg_user_id"] == actor_user_id and r["role"] == "owner" for r in rows),
        admins=[
            WebAdminEntry(
                tg_user_id=r["tg_user_id"],
                tg_name=r.get("tg_name"),
                role=r.get("role") or "admin",
                added_at=str(r.get("added_at")) if r.get("added_at") else None,
                is_you=(r["tg_user_id"] == actor_user_id),
            )
            for r in rows
        ],
    )


@router.get(
    "/web/group/{group_token}/health",
    response_model=WebHealthResponse,
    summary="Admin checklist: what this group needs attention on (requires web-admin identity)",
)
async def web_group_health(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> WebHealthResponse:
    chat_id, _actor = await _require_web_admin(group_token, id_token or "")
    from services import group_health as health_svc
    return WebHealthResponse(**health_svc.check(chat_id))


def _member_of(group_token: str, id_token: str) -> tuple[int, int]:
    """(chat_id, tg_user_id) for a signed-in member of THIS group."""
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Invalid group token")
    chat_id = int(chat["chat_id"])
    uid = require_identity(id_token, detail="Sign in with Telegram first.", chat_id=chat_id)
    return chat_id, uid


def _require_taking_part(chat_id: int, uid: int) -> None:
    """403 unless this person may take part here (services.local_groups.may_take_part):
    a group with join approval is for its approved members, not anyone signed in."""
    from services.local_groups import may_take_part
    if not may_take_part(chat_id, uid):
        raise HTTPException(status_code=403, detail="This group is for its members — ask to join first.")


@router.get(
    "/web/group/{group_token}/activity",
    summary="The group's recent activity, newest first (members only)",
    include_in_schema=False,
)
async def web_group_activity(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> dict:
    # Members only, like the chat a Telegram group's members read — not
    # anyone holding the group link (services/activity.py).
    chat_id, uid = _member_of(group_token, id_token or "")
    _require_taking_part(chat_id, uid)
    from services import activity
    return {"days": activity.WINDOW_DAYS, "items": activity.feed(chat_id)}


@router.get(
    "/web/group/{group_token}/recap",
    response_model=WebRecapResponse,
    summary="The signed-in member's own recap in this group",
)
async def web_my_recap(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> WebRecapResponse:
    chat_id, uid = _member_of(group_token, id_token or "")
    info = _db.get_member_display_info(chat_id, uid) or {}
    r = stats_svc.recap(chat_id, uid, info.get("first_name") or "")
    return WebRecapResponse(**r, text=stats_svc.recap_text(r))


@router.get(
    "/web/group/{group_token}/stats/member",
    response_model=WebMemberStatsResponse,
    summary="Another member's or guest's stats in this group (signed-in members)",
)
async def web_member_stats(
    group_token: str = Path(...),
    user_id: Optional[int] = Query(None, description="A member's Telegram id (from the leaderboard)"),
    name: Optional[str] = Query(None, max_length=100, description="A guest's name"),
    id_token: Optional[str] = Depends(identity_from_header),
) -> WebMemberStatsResponse:
    # Web parity for /stats @user: any signed-in member of THIS group may see
    # anyone's record in it (stats are open to all, 2026-11-22). Not for a
    # bare group link — that only ever reaches guest stats, on /stats.
    chat_id, viewer = _member_of(group_token, id_token or "")
    # A portal sign-in token isn't bound to one chat — check the viewer is
    # actually known in this group before showing anyone's record.
    # An ACTIVE member (or admin): someone who left or was removed keeps their row.
    if not (_db.is_active_chat_member(chat_id, viewer) or _db.is_web_admin(chat_id, viewer)):
        raise HTTPException(status_code=403, detail="Only members of this group can see members' stats.")
    if user_id:
        p = stats_svc.member_stats(chat_id, user_id=user_id)
        info = _db.get_member_display_info(chat_id, user_id) or {}
        display, kind = info.get("first_name") or info.get("username") or "", "real"
        if not display and p:
            display = next((e["display_name"] for e in stats_svc.leaderboard(chat_id, limit=100)["entries"]
                            if e.get("user_id") == user_id), "") or "Member"
    elif name:
        # Always a guest here (members come by id), so never resolved against
        # members: a guest called "Amit" is still found in Amit's group.
        guest = name.strip()
        if not _db.find_proxy_in_chat(chat_id, guest):
            raise HTTPException(status_code=404, detail="No stats for that name in this group.")
        p = stats_svc.member_stats(chat_id, proxy_name=guest)
        display, kind = guest, "proxy"
    else:
        raise HTTPException(status_code=422, detail="Pick a member.")
    if not p:
        raise HTTPException(status_code=404, detail="No games on record for them in this group yet.")
    return WebMemberStatsResponse(display_name=display, kind=kind, personal=p)


@router.get(
    "/web/group/{group_token}/rollcalls/{rollcall_id}/weather",
    response_model=WebWeatherResponse,
    summary="Forecast for an open rollcall of this group (signed-in members)",
)
async def web_rollcall_weather(
    group_token: str = Path(...),
    rollcall_id: int = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> WebWeatherResponse:
    # Signed-in only: each call can reach the forecast services, and the
    # group link alone is shared freely. Cached per place and hour anyway.
    chat_id, _uid = _member_of(group_token, id_token or "")
    _require_taking_part(chat_id, _uid)
    from rollcall_manager import manager as _mgr
    from services import weather as weather_svc
    rc = next((r for r in _mgr.get_rollcalls(chat_id) if r.id == rollcall_id), None)
    if rc is None:
        raise HTTPException(status_code=404, detail="That rollcall isn't open in this group.")
    result = await weather_svc.rollcall_weather(rc)
    if result["ok"]:
        weather_svc.remember(rc.id, result["text"])
    return WebWeatherResponse(ok=result["ok"], text=result["text"])


@router.post(
    "/web/group/{group_token}/rollcalls/{rollcall_id}/teams",
    response_model=WebTeamsResponse,
    summary="Make, reshuffle, move, swap, lock or publish teams (signed-in members; lock/publish need admin)",
)
async def web_rollcall_teams(
    body: WebTeamsActionRequest,
    group_token: str = Path(...),
    rollcall_id: int = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> WebTeamsResponse:
    # Same rules as the Telegram sheet (services.teams): any member may
    # make, reshuffle and move until the teams lock; lock/unlock and
    # publish are an admin's call. Signed-in only, so every move has a name on it.
    chat_id, uid = _member_of(group_token, id_token or "")
    _require_taking_part(chat_id, uid)
    from rollcall_manager import manager as _mgr
    from services import teams as teams_svc
    from services import lineup as lineup_svc
    from services.common import find_rollcall_index
    from services.web import with_lineup
    from exceptions import incorrectParameter, insufficientPermissions
    if find_rollcall_index(chat_id, rollcall_id, _mgr) is None:
        raise HTTPException(status_code=404, detail="That rollcall isn't open in this group.")
    is_admin = (await check_web_admin_live(chat_id, uid)
                if body.action in ("lock", "unlock", "publish", "clear_versions") else False)
    actor = await _actor_display_name(chat_id, uid)
    if actor == "(web admin)":
        actor = "a member"
    post, message = None, ""
    try:
        async with _mgr.get_chat_write_lock(chat_id):
            idx = find_rollcall_index(chat_id, rollcall_id, _mgr)
            if idx is None:
                raise HTTPException(status_code=404, detail="That rollcall isn't open in this group.")
            rc = _mgr.get_rollcall(chat_id, idx)
            if body.action == "form":
                v = teams_svc.form(rc, body.count or teams_svc.DEFAULT_TEAMS, actor, actor_id=uid)
                message = f"{v['count']} teams made."
            elif body.action == "reshuffle":
                v = teams_svc.reshuffle(rc, actor, actor_id=uid)
                message = "Reshuffled."
            elif body.action == "move":
                if not body.who_key or not body.team_no:
                    raise incorrectParameter("Pick a player and a team.")
                v = teams_svc.move(rc, body.who_key, body.team_no, actor, actor_id=uid)
                message = f"{v['moved']['name']} → Team {v['moved']['team']}."
            elif body.action == "swap":
                if not body.who_key or not body.with_key:
                    raise incorrectParameter("Pick two players.")
                v = teams_svc.swap(rc, body.who_key, body.with_key, actor, actor_id=uid)
                message = "{} ⇄ {}.".format(*v.pop("swapped"))
            elif body.action in ("lock", "unlock"):
                v = teams_svc.set_locked(rc, body.action == "lock", is_admin, actor, actor_id=uid)
                message = "Teams locked." if body.action == "lock" else "Teams unlocked."
            elif body.action == "lineup_side":
                lineup_svc.set_side(rc, body.side, actor)
                v = teams_svc.view(rc)
                message = f"{body.side}-a-side."
                teams_svc.log_change(rc, actor, uid, f"set {body.side} players a side")
            elif body.action == "lineup_formation":
                lineup_svc.set_formation(rc, body.team_no, body.formation or "", actor)
                v = teams_svc.view(rc)
                message = f"Formation {body.formation}."
                teams_svc.log_change(rc, actor, uid, f"set Team {teams_svc.LABELS[body.team_no - 1]}'s "
                                                     f"formation to {body.formation}")
            elif body.action == "lineup_place":
                if not body.who_key or not body.team_no:
                    raise incorrectParameter("Pick a player and a spot.")
                lineup_svc.place(rc, body.who_key, body.team_no, body.position or None, actor)
                v = teams_svc.view(rc)
            elif body.action == "lineup_fill":
                lineup_svc.fill(rc, actor)
                v = teams_svc.view(rc)
                message = "Empty spots filled from the subs."
                teams_svc.log_change(rc, actor, uid, "filled the empty spots from the subs")
            elif body.action == "lineup_clear":
                lineup_svc.clear(rc, actor)
                v = teams_svc.view(rc)
                message = "Everyone moved to subs."
                teams_svc.log_change(rc, actor, uid, "moved everyone to the subs")
            elif body.action == "lineup_captain":
                if not body.team_no or body.position not in ("C", "VC"):
                    raise incorrectParameter("Pick a team and captain (C) or vice-captain (VC).")
                lineup_svc.set_captain(rc, body.team_no, body.who_key or None, body.position, actor)
                v = teams_svc.view(rc)
                teams_svc.log_change(rc, actor, uid, ("cleared" if not body.who_key else "set") +
                                     f" Team {teams_svc.LABELS[body.team_no - 1]}'s "
                                     + ("captain" if body.position == "C" else "vice-captain"))
                message = ("Captain" if body.position == "C" else "Vice-captain") + (" set." if body.who_key else " cleared.")
            elif body.action == "lineup_bat":
                if not body.who_key or not body.team_no:
                    raise incorrectParameter("Pick a batter.")
                lineup_svc.move_batter(rc, body.team_no, body.who_key, body.position or "", actor)
                v = teams_svc.view(rc)
            elif body.action == "restore":
                if not body.version:
                    raise incorrectParameter("Pick a version.")
                v = teams_svc.restore(rc, body.version, actor, actor_id=uid)
                message = f"Restored version {v['restored']}."
            elif body.action == "clear_versions":
                n = teams_svc.clear_versions(rc, is_admin, actor, actor_id=uid)
                v = teams_svc.view(rc)
                message = f"Cleared {n} saved version(s)." if n else "Nothing to clear."
            else:
                v, post = teams_svc.publish(rc, is_admin, actor, actor_id=uid)
                message = f"Posted to the group (version {v['published']['no']})."
    except insufficientPermissions as e:
        raise HTTPException(status_code=403, detail=str(e))
    except incorrectParameter as e:
        raise HTTPException(status_code=409, detail=str(e))
    if post:
        from handlers.teams import post_published
        from identity_space import is_local_chat
        if is_local_chat(chat_id):
            lineup_svc.publish_content(rc, v, post)   # no chat to post to — still tells webhooks
        else:
            await post_published(chat_id, rc, v, post, actor,
                                 as_picture=(body.post_as == "picture"), via=" (via web)")
    from identity_space import is_local_chat
    if not is_local_chat(chat_id):
        # Bring the game's sheets in Telegram up to date — edited in place,
        # no new message, no ping. In the background: a paced edit must not
        # hold up the page.
        from handlers.teams import refresh_sheets
        from utils.tasks import spawn
        spawn(refresh_sheets(chat_id, rollcall_id))
    for k in ("moved", "restored", "published"):
        v.pop(k, None)
    return WebTeamsResponse(**with_lineup(rc, v), message=message)


@router.post(
    "/web/group/{group_token}/admins/role",
    response_model=WebAdminListResponse,
    summary="Promote an admin to owner, or step an owner down (owners only)",
)
async def web_set_admin_role(
    body: WebSetAdminRoleRequest,
    group_token: str = Path(...),
) -> WebAdminListResponse:
    chat_id, actor_user_id = await _require_web_admin(group_token, body.id_token)
    actor_name = await _actor_display_name(chat_id, actor_user_id)

    from services import admin as admin_svc
    from exceptions import insufficientPermissions, incorrectParameter
    from rollcall_manager import manager as _mgr
    try:
        # Serialised, because the last-owner guard is a read followed by a
        # write in a separate transaction. Two demotions arriving together at
        # a chat with exactly two owners would both read 2, both pass, and
        # both write — leaving nobody who can administer the group. The chat
        # write lock is how every other multi-step mutation here is made
        # atomic, so this uses it rather than inventing a second mechanism.
        async with _mgr.get_chat_write_lock(chat_id):
            if body.role == "owner":
                admin_svc.promote_to_owner(chat_id, body.tg_user_id,
                                           actor_user_id=actor_user_id, actor_name=actor_name)
            elif body.role == "admin":
                admin_svc.demote_to_admin(chat_id, body.tg_user_id,
                                          actor_user_id=actor_user_id, actor_name=actor_name)
            else:
                raise HTTPException(status_code=422, detail="role must be 'owner' or 'admin'")
    except insufficientPermissions as e:
        # 403 rather than 500: "you're not an owner" and "that's the last
        # owner" are both answers, not failures.
        raise HTTPException(status_code=403, detail=str(e))
    except incorrectParameter as e:
        raise HTTPException(status_code=404, detail=str(e))

    return await web_list_admins(group_token=group_token, id_token=body.id_token)
