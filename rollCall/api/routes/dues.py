"""
Dues & Treasury REST routes.

All endpoints live under /web/group/{group_token}/dues/... so they share the
same group-token auth pattern as the rest of the web API.

Auth model:
  GET  endpoints — id_token as query param (no request body needed for reads)
  POST / PUT / PATCH / DELETE — id_token in the request body (or query param
      for DELETE, where a body is non-standard)

Access levels:
  • Any verified member: GET /dues/my, GET /dues/fund
  • Admin only (is_web_admin): all other reads + all writes
  • mark-paid: admin OR the game's designated collector (service enforces this)

Dues guard:
  • All operational endpoints reject requests when dues_enabled=0 for the group.
  • enable / disable bypass this guard.
"""
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from fastapi.responses import Response

import db as _db
from api.identity import identity_from_header, require_identity, require_scoped_identity
from api.web_admin import check_web_admin_live
from identity_space import is_local_chat
from api.schemas.dues import (
    DuesAddAdhocRequest,
    DuesAdjustRequest,
    DuesGameCollectorRequest,
    DuesGameFeeRequest,
    DuesGamePenaltiesRequest, DuesGamePenaltyRequest,
    DuesGamePlayerRemoveRequest, DuesGamePlayerRequest,
    DuesCancelGameRequest,
    DuesCloseGameRequest,
    DuesClosePreviewResponse,
    DuesEnableRequest,
    DuesFundExpenseRequest,
    DuesFundHistoryResponse,
    DuesFundResponse,
    DuesFundTopupRequest,
    DuesImportRequest,
    DuesMarkPaidRequest,
    DuesPayBackRequest,
    DuesMarkPenaltyRequest,
    DuesMemberBalance,
    DuesMyResponse,
    DuesNewSeasonRequest,
    DuesReimburseRequest,
    DuesSelfPaidRequest,
    DuesSetCollectorRequest,
    DuesSettingsPatchRequest,
    DuesSettingsResponse,
    DuesSummaryResponse,
    DuesTiersResponse,
    DuesUpsertTierRequest,
    DuesWaiveRequest,
    DuesEntry,
    FundTransaction,
    PenaltyTier,
)
from rollcall_manager import manager as _mgr
from services import dues as dues_svc
from services import my_dues as mine

def _page_reads_paise(request: Request) -> None:
    """A page opened before ₹ had paise sends 300 for ₹300, which is now ₹3.
    The page names the unit it uses; one that doesn't must reload first."""
    if request.method not in ("POST", "PUT", "PATCH"):
        return
    chat = _db.get_chat_by_group_web_token(request.path_params.get("group_token") or "")
    import money as _money
    if chat and _money.in_paise(int(chat["chat_id"])) and request.headers.get("X-Money-Decimals") != "2":
        raise HTTPException(status_code=409, detail="Amounts can have paise now. Refresh the page and try again.")


router = APIRouter(dependencies=[Depends(_page_reads_paise)])
log = logging.getLogger(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _resolve_chat(group_token: str) -> dict:
    chat = _db.get_chat_by_group_web_token(group_token)
    if not chat:
        raise HTTPException(status_code=404, detail="Invalid group token")
    return chat


def _require_identity(id_token: str, chat_id: int) -> int:
    # chat_id is required, not optional: every dues route is one group's, and
    # a /weblogin identity is only valid inside the group that issued it.
    return require_identity(
        id_token, detail="Verify with Telegram to use dues features.",
        chat_id=chat_id,
    )


async def _require_admin(chat_id: int, id_token: str) -> int:
    user_id = _require_identity(id_token, chat_id)
    if not await check_web_admin_live(chat_id, user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not an admin for this group.",
        )
    return user_id


def _require_dues(chat: dict) -> None:
    if not chat.get("dues_enabled"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Dues is not enabled for this group. An admin must run /enable_dues first.",
        )


def _actor_name(chat_id: int, user_id: int) -> str:
    try:
        info = _db.get_member_display_info(chat_id, user_id)
        if info:
            return info.get("first_name") or "(web)"
    except Exception:
        pass
    return "(web)"


async def _announce(chat_id: int, text: Optional[str]) -> None:
    """Post a ledger announcement to the Telegram group.

    Ledger mutations must land in the group chat history regardless of which
    surface triggered them — the announcement is the reconstruction source if
    the DB is ever lost (CLAUDE.md durability rule). Best-effort: a send
    failure is logged loudly but doesn't fail the API call, since the DB
    write has already committed.
    """
    if not text:
        return
    try:
        from bot_state import send_md_fallback
        # On record in the chat, without buzzing everyone's phone: what the
        # group must act on (a settled game, the reminder) is sent elsewhere.
        await send_md_fallback(chat_id, text, disable_notification=True)
    except Exception:
        log.exception(
            "ledger announcement failed for chat %s — group history is missing this mutation",
            chat_id,
        )


async def _post_payment(chat_id: int, result: dict) -> None:
    """A payment goes in the chat's one quiet Payments message, as on Telegram."""
    try:
        from handlers.payment_panel import post_payment
        await post_payment(chat_id, result)
    except Exception:
        log.exception("payment message failed for chat %s — group history is missing it", chat_id)


async def _after_settle(chat_id: int, result: dict, rc_number: int = 0) -> None:
    """What follows a settle on Telegram follows one made here too (one
    implementation — handlers.dues._finish_settle_dues): the announcement,
    QR, receipt, the settle reminder unpinned, "Who still owes" (not in shh),
    and a note of any games still to settle. A web-only group has no chat
    beyond the announcement's best-effort send."""
    if is_local_chat(chat_id):
        await _announce(chat_id, result.get("announcement"))
        return
    try:
        from handlers.dues import _finish_settle_dues
        await _finish_settle_dues(chat_id, result, rc_idx_fallback=rc_number)
    except Exception:
        log.exception("post-settle messages failed for chat %s — group history may be missing "
                      "this settlement", chat_id)


def _ledger_identity(chat_id: int, user_id, proxy_name, allow_member: bool = False):
    """The identity a balances-row action names, checked against this group:
    someone with ledger rows here (or, with allow_member, an active member).
    None when the caller named nobody (the name is resolved instead)."""
    if user_id is None and not proxy_name:
        return None
    for b in dues_svc.all_dues(chat_id, nonzero_only=False)["balances"]:
        if user_id is not None and b.get("user_id") == user_id:
            return user_id
        if user_id is None and b.get("user_id") is None and \
                (b.get("member_name") or "").lower() == proxy_name.strip().lower():
            return b["member_name"]
    if allow_member and user_id is not None and _db.is_active_chat_member(chat_id, user_id):
        return user_id
    raise HTTPException(status_code=404, detail="That person has no dues record in this group.")


def _in_player_identity(rollcall_id: int, user_id, proxy_name):
    """An IN player of this game, by id or guest name; 404 otherwise."""
    for u in _db.get_rollcall_in_users(rollcall_id):
        if u.get("proxy_name") is not None:
            if user_id is None and proxy_name and u["proxy_name"].lower() == proxy_name.strip().lower():
                return u["proxy_name"], u["proxy_name"]
        elif user_id is not None and u.get("user_id") == user_id:
            return user_id, (u.get("first_name") or str(user_id))
    raise HTTPException(status_code=404, detail="They weren't IN for this game.")


def _penalty_person(chat_id: int, rollcall_id: int, user_id, proxy_name) -> dict:
    """Who a penalty names: an IN player, or someone an admin added by hand
    (services.dues.penalty_addable — this group's people only)."""
    try:
        ident, name = _in_player_identity(rollcall_id, user_id, proxy_name)
        return {"_identity": ident, "member_name": name}
    except HTTPException:
        for o in dues_svc.penalty_addable(chat_id, rollcall_id):
            if (o["user_id"] == user_id if user_id is not None else
                    o["user_id"] is None and proxy_name
                    and o["member_name"].lower() == proxy_name.strip().lower()):
                return o
        raise HTTPException(status_code=404, detail="That person isn't in this group.")


# ── Read endpoints ────────────────────────────────────────────────────────────

@router.get(
    "/web/group/{group_token}/dues/my",
    response_model=DuesMyResponse,
    summary="Authenticated user's dues balance and recent ledger entries",
)
async def get_my_dues(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> DuesMyResponse:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    user_id = _require_identity(id_token, chat_id)

    result = dues_svc.my_dues(chat_id, user_id)
    settings = dues_svc.get_dues_settings(chat_id)

    dest = dues_svc.pay_to(chat_id, user_id)
    return DuesMyResponse(
        balance=result["balance"],
        why=dues_svc.credit_reason(chat_id, user_id) or None,
        entries=[DuesEntry(**{**e, "memo": dues_svc.memo_text(e, chat_id) or None}, game=dues_svc.entry_game(chat_id, e)) for e in result["entries"]],
        upi_vpa=dest["handle"],
        collector_name=dest["collector_name"],
        game_title=dest["game_title"],
        treasury_upi=dest["treasury"],
        payees=dues_svc.payees(chat_id, user_id),
        games=mine.games(chat_id, user_id),
        dues_self_paid_mode=settings.get("dues_self_paid_mode") or "auto",
        currency=__import__("money").meta(chat_id),
    )


@router.get(
    "/web/group/{group_token}/dues/summary",
    response_model=DuesSummaryResponse,
    summary="All member dues balances (admin only)",
)
async def get_dues_summary(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
    nonzero_only: bool = Query(False, description="Only return members with a non-zero balance"),
) -> DuesSummaryResponse:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    await _require_admin(chat_id, id_token)

    result = dues_svc.all_dues(chat_id, nonzero_only=nonzero_only)
    fund = dues_svc.fund_summary(chat_id)

    why = {(b["user_id"], b["member_name"]): b["why"] for b in dues_svc.credits(chat_id, result["balances"])}
    return DuesSummaryResponse(
        balances=[DuesMemberBalance(**b, why=why.get((b["user_id"], b["member_name"]))) for b in result["balances"]],
        fund_balance=fund["fund_balance"],
        games=mine.by_game(chat_id),
    )


@router.get(
    "/web/group/{group_token}/dues/fund",
    response_model=DuesFundResponse,
    summary="Group fund balance (any verified member)",
)
async def get_fund(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> DuesFundResponse:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    _require_identity(id_token, chat_id)

    result = dues_svc.fund_summary(chat_id)
    return DuesFundResponse(fund_balance=result["fund_balance"])


@router.get(
    "/web/group/{group_token}/dues/fund/history",
    response_model=DuesFundHistoryResponse,
    summary="Paginated fund transaction history (admin only)",
)
async def get_fund_history(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
    limit: int = Query(15, ge=1, le=50),
    offset: int = Query(0, ge=0),
) -> DuesFundHistoryResponse:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    await _require_admin(chat_id, id_token)

    result = dues_svc.fund_history(chat_id, limit=limit, offset=offset)
    fund = dues_svc.fund_summary(chat_id)

    return DuesFundHistoryResponse(
        transactions=[FundTransaction(**t) for t in result["transactions"]],
        total=result["total"],
        limit=result["limit"],
        offset=result["offset"],
        fund_balance=fund["fund_balance"],
        last_month=dues_svc.fund_statement_text(chat_id, *dues_svc.last_month(chat_id)) if offset == 0 else "",
    )


@router.get(
    "/web/group/{group_token}/dues/tiers",
    response_model=DuesTiersResponse,
    summary="List penalty tiers for this group (admin only)",
)
async def get_tiers(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> DuesTiersResponse:
    chat = _resolve_chat(group_token)
    chat_id = int(chat["chat_id"])
    await _require_admin(chat_id, id_token)

    result = dues_svc.list_penalty_tiers(chat_id)
    return DuesTiersResponse(tiers=[PenaltyTier(**t) for t in result["tiers"]])


@router.get(
    "/web/group/{group_token}/dues/settings",
    response_model=DuesSettingsResponse,
    summary="Current dues settings — UPI VPA, round step, enabled flag (admin only)",
)
async def get_settings(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> DuesSettingsResponse:
    chat = _resolve_chat(group_token)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, id_token)

    from services import dues_record
    settings = dues_svc.get_dues_settings(chat_id)
    import money as _money
    return DuesSettingsResponse(
        upi_vpa=settings.get("upi_vpa"),
        currency=_money.meta(chat_id),
        currencies=sorted(_money.CURRENCIES),
        dues_round_step=settings.get("dues_round_step") or 10,
        dues_enabled=bool(chat.get("dues_enabled")),
        **{k: settings.get(k) for k in ("treasury_upi", "weekly_nudge", "weekly_report", "collector_rotation")
           if settings.get(k) is not None},
        dues_self_paid_mode=settings.get("dues_self_paid_mode") or "auto",
        dues_record=dues_record.is_on(chat_id),
        dues_record_email=dues_record.mail_state(chat_id, actor_uid),
    )


# ── Enable / Disable ──────────────────────────────────────────────────────────

@router.get(
    "/web/group/{group_token}/dues/by-game",
    summary="Who still owes, game by game: fees, penalties and people (admin only)",
)
async def get_dues_by_game(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    await _require_admin(chat_id, id_token)
    return {"games": mine.by_game(chat_id)}


@router.post(
    "/web/group/{group_token}/dues/enable",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Enable dues for this group and seed default penalty tiers (admin only)",
)
async def enable_dues(
    body: DuesEnableRequest,
    group_token: str = Path(...),
) -> None:
    chat = _resolve_chat(group_token)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)

    dues_svc.enable(chat_id)
    _db.log_admin_action(chat_id, actor_uid, actor_name, "enable_dues")
    await _announce(chat_id, f"✅ Dues & Treasury enabled (by {actor_name}, via web)")


@router.post(
    "/web/group/{group_token}/dues/disable",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Disable dues for this group (admin only). Existing ledger data is preserved.",
)
async def disable_dues(
    body: DuesEnableRequest,
    group_token: str = Path(...),
) -> None:
    chat = _resolve_chat(group_token)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)

    _db.update_chat_settings(chat_id, dues_enabled=0)
    _db.log_admin_action(chat_id, actor_uid, actor_name, "disable_dues")
    await _announce(chat_id, f"⛔ Dues & Treasury disabled (by {actor_name}, via web) — ledger data preserved")


# ── Game close & cancel ───────────────────────────────────────────────────────

@router.post(
    "/web/group/{group_token}/dues/close-game",
    summary="Financially close the most recent game — splits costs and writes ledger entries (admin only)",
)
async def close_game(
    body: DuesCloseGameRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)

    async with _mgr.get_chat_write_lock(chat_id):
        if body.rollcall_id is not None:
            now = dues_svc.game_preview(chat_id, body.rollcall_id, body.subsidy)   # this group's, ended, unsettled
            # The share the page showed (as Telegram's Settle button carries):
            # changed since — another admin, a corrected cost — nobody agreed to it.
            if body.per_head is not None and (now["per_head"], now["subsidy"]) != (body.per_head, body.subsidy):
                raise HTTPException(status_code=409, detail="The amounts changed since you checked them. "
                                                            "Look again, then settle.")
        result = await dues_svc.close_game(
            chat_id,
            subsidy=body.subsidy,
            admin_uid=actor_uid,
            admin_name=actor_name,
            rc_number=body.rc_number,
            target_rollcall_id=body.rollcall_id,
        )

    await _after_settle(chat_id, result, body.rc_number)
    return {
        "rollcall_id": result["rollcall_id"],
        "title": result["title"],
        "ground_cost": result["ground_cost"],
        "subsidy": result["subsidy"],
        "per_head": result["per_head"],
        "remainder": result["remainder"],
        "in_count": result["in_count"],
        "fund_balance_after": result["fund_balance_after"],
        "announcement": result["announcement"],
    }


@router.post(
    "/web/group/{group_token}/dues/cancel-game",
    summary="Reverse dues for a closed game via compensating entries (admin only). n_index=0 means the latest.",
)
async def cancel_game_dues(
    body: DuesCancelGameRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)

    async with _mgr.get_chat_write_lock(chat_id):
        # Fetch inside the lock so a concurrent close_game cannot shift ordering
        # between the lookup and the reversal, and to prevent double-reversal
        # from two concurrent API calls on the same game.
        if body.rollcall_id is not None:
            if _db.get_game_closure(body.rollcall_id) is None:
                raise HTTPException(
                    status_code=409,
                    detail="That game has no dues to cancel — already cancelled or never settled.",
                )
            target_rc_id = body.rollcall_id
        else:
            closure = _db.get_nth_game_closure(chat_id, body.n_index)
            if closure is None:
                raise HTTPException(status_code=404, detail="No game closure found at that position.")
            target_rc_id = closure["rollcall_id"]
        result = dues_svc.cancel_game_credit(
            chat_id, target_rc_id, actor_uid, actor_name
        )
    await _announce(chat_id, result.get("announcement"))
    return result


# ── Penalty, payment, and adjustment ops ─────────────────────────────────────

@router.post(
    "/web/group/{group_token}/dues/mark-penalty",
    summary="Charge a named penalty tier to a member (admin only)",
)
async def mark_penalty(
    body: DuesMarkPenaltyRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)

    async with _mgr.get_chat_write_lock(chat_id):
        result = dues_svc.mark_penalty(
            chat_id, body.tier_name, body.member_name, actor_uid, actor_name
        )
    await _announce(chat_id, result.get("announcement"))
    return result


@router.get(
    "/web/group/{group_token}/dues/payees",
    summary="What one member owes, by who gets it (admin or a collector)",
)
async def member_payees(
    group_token: str = Path(...),
    user_id: Optional[int] = Query(None),
    proxy_name: Optional[str] = Query(None, max_length=100),
    game: Optional[int] = Query(None, ge=0, description="Only this game's part (0: no game in particular)"),
    id_token: Optional[str] = Depends(identity_from_header),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = _require_identity(id_token, chat_id)
    if not _db.has_ever_been_collector(chat_id, actor_uid):
        await _require_admin(chat_id, id_token)
    if _ledger_identity(chat_id, user_id, proxy_name) is None:
        raise HTTPException(status_code=422, detail="Say whose dues.")
    guest = proxy_name if user_id is None else None
    return {"payees": dues_svc.by_receiver(dues_svc.payees(chat_id, user_id, guest) if game is None
                                           else dues_svc.payees_for(chat_id, user_id, guest, game))}


@router.post(
    "/web/group/{group_token}/dues/mark-paid",
    summary="Record a payment from a member. Allowed for admin or the game's designated collector.",
)
async def mark_paid(
    body: DuesMarkPaidRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = _require_identity(body.id_token, chat_id)
    actor_name = _actor_name(chat_id, actor_uid)
    is_admin = bool(await check_web_admin_live(chat_id, actor_uid))
    if (body.game is None) != (body.shown is None):
        raise HTTPException(status_code=422, detail="Send game and shown together.")

    async with _mgr.get_chat_write_lock(chat_id):
        known = _ledger_identity(chat_id, body.user_id, body.proxy_name)
        result = dues_svc.mark_paid(
            chat_id, body.member_name, actor_uid, actor_name,
            amount=body.amount, is_admin=is_admin, known_identity=known, receiver=body.receiver,
            allow_extra=body.allow_extra, game=body.game, shown=body.shown,
        )
    await _post_payment(chat_id, result)
    return result


@router.post(
    "/web/group/{group_token}/dues/pay-back",
    summary="Someone in credit got their money back (admin only)",
)
async def pay_back(
    body: DuesPayBackRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    if body.user_id is None and not body.proxy_name:
        raise HTTPException(status_code=422, detail="Say who was paid back.")
    async with _mgr.get_chat_write_lock(chat_id):
        result = dues_svc.pay_back(
            chat_id, body.proxy_name or str(body.user_id), actor_uid, _actor_name(chat_id, actor_uid),
            known_identity=_ledger_identity(chat_id, body.user_id, body.proxy_name), amount=body.amount)
    await _post_payment(chat_id, result)
    return result


@router.post(
    "/web/group/{group_token}/dues/waive",
    summary="Waive part or all of a member's outstanding dues (admin only)",
)
async def waive(
    body: DuesWaiveRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)

    async with _mgr.get_chat_write_lock(chat_id):
        result = dues_svc.waive(
            chat_id, body.member_name, body.amount, body.reason,
            actor_uid, actor_name,
            known_identity=_ledger_identity(chat_id, body.user_id, body.proxy_name),
        )
    await _announce(chat_id, result.get("announcement"))
    return result


@router.post(
    "/web/group/{group_token}/dues/reimburse",
    summary="Issue a reimbursement credit to a member (admin only)",
)
async def reimburse(
    body: DuesReimburseRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)

    async with _mgr.get_chat_write_lock(chat_id):
        result = dues_svc.reimburse(
            chat_id, body.member_name, body.amount, body.reason,
            actor_uid, actor_name,
            known_identity=_ledger_identity(chat_id, body.user_id, body.proxy_name, allow_member=True),
        )
    await _announce(chat_id, result.get("announcement"))
    return result


@router.post(
    "/web/group/{group_token}/dues/adjust",
    summary="Add to or credit a member's balance directly (admin only) — same as /adjust_dues",
)
async def adjust(
    body: DuesAdjustRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)
    async with _mgr.get_chat_write_lock(chat_id):
        result = dues_svc.adjust_dues(
            chat_id, body.member_name, body.amount, body.reason, actor_uid, actor_name,
            known_identity=_ledger_identity(chat_id, body.user_id, body.proxy_name, allow_member=True),
        )
    sign = "+" if result["amount"] > 0 else "−"
    import money as _m
    from utils.text import esc_md
    announcement = (f"🧾 Balance adjusted: {esc_md(result['member_name'])} "
                    f"{sign}{_m.fmt(chat_id, abs(result['amount']))} — {esc_md(result['reason'])} "
                    f"(now {_m.fmt(chat_id, result['balance'])}, by {esc_md(actor_name)})")
    await _announce(chat_id, announcement)
    return {**result, "announcement": announcement}


# ── Settle one game, by id (the web settle card) ─────────────────────────────

@router.get(
    "/web/group/{group_token}/dues/unsettled",
    summary="Ended games not settled yet, newest first (admin only)",
)
async def unsettled(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    await _require_admin(chat_id, id_token)
    return {"games": dues_svc.unsettled_games(chat_id)}


@router.get(
    "/web/group/{group_token}/dues/game/{rollcall_id}",
    summary="Settle preview for one ended game: split, players, collector, review state (admin only)",
)
async def game_preview(
    rollcall_id: int,
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
    subsidy: int = Query(0, ge=0),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    await _require_admin(chat_id, id_token)
    out = dues_svc.game_preview(chat_id, rollcall_id, subsidy)
    out["tiers"] = [{"name": t["name"], "amount": t["amount"], "is_ditch": bool(t.get("is_ditch")),
                     "late": t.get("late_minutes_threshold") is not None}
                    for t in _db.get_penalty_tiers(chat_id)]
    return out


@router.post(
    "/web/group/{group_token}/dues/game/{rollcall_id}/fee",
    summary="Set the ground cost of an ended, unsettled game (admin only)",
)
async def game_fee(
    rollcall_id: int,
    body: DuesGameFeeRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    async with _mgr.get_chat_write_lock(chat_id):
        return dues_svc.set_game_fee(chat_id, rollcall_id, body.fee, actor_uid,
                                     _actor_name(chat_id, actor_uid))


@router.post(
    "/web/group/{group_token}/dues/game/{rollcall_id}/player",
    summary="Someone played an ended, unsettled game without voting: they share its cost (admin only)",
)
async def game_player(
    rollcall_id: int,
    body: DuesGamePlayerRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    from services import players
    async with _mgr.get_chat_write_lock(chat_id):
        return players.add(chat_id, rollcall_id, actor_uid, _actor_name(chat_id, actor_uid), user_id=body.user_id,
                           guest=body.proxy_name, new_name=body.new_name)


@router.post(
    "/web/group/{group_token}/dues/game/{rollcall_id}/player/remove",
    summary="Take an added player off an unsettled game again (admin only)",
)
async def game_player_remove(
    rollcall_id: int,
    body: DuesGamePlayerRemoveRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    from services import players
    async with _mgr.get_chat_write_lock(chat_id):
        return players.remove(chat_id, rollcall_id, body.key, actor_uid, _actor_name(chat_id, actor_uid))


@router.post(
    "/web/group/{group_token}/dues/game/{rollcall_id}/penalty",
    summary="Charge a penalty tier to one person for an unsettled game (admin only)",
)
async def game_penalty(
    rollcall_id: int,
    body: DuesGamePenaltyRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)
    ghost_noted = False
    async with _mgr.get_chat_write_lock(chat_id):
        preview = dues_svc.game_preview(chat_id, rollcall_id)   # this group's, ended, unsettled
        player = _penalty_person(chat_id, rollcall_id, body.user_id, body.proxy_name)
        ident, name = player["_identity"], player["member_name"]
        res = dues_svc.charge_tier(chat_id, rollcall_id, body.tier_name, [player],
                                   actor_uid, actor_name)
        # The no-show penalty is also the no-show, as on Telegram's penalty
        # panel — while this game's review is still open (after it, the
        # review already decided who came). The review then shows them ticked
        # and never forgives them (services.ghost.recorded).
        if not res["errors"] and res["tier"].get("is_ditch") and preview["review_open"]:
            from services import ghost as ghost_svc
            rows = ghost_svc.candidates(rollcall_id)
            if ident in {r["proxy_name"] if r.get("proxy_name") is not None else r.get("user_id") for r in rows}:
                ghost_svc.apply_marking(chat_id, rollcall_id, {ident}, rows)
                ghost_noted = True
    if res["errors"]:
        raise res["errors"][0][1]
    tier = res["tier"]
    import money as _m
    from utils.text import esc_md
    announcement = (f"⚠️ Penalty *{esc_md(tier['name'])}* ({_m.fmt(chat_id, tier['amount'])}) "
                    f"applied to: {esc_md(name)}" + (" (recorded as a no-show)" if ghost_noted else ""))
    await _announce(chat_id, announcement)
    return {"member_name": name, "tier_name": tier["name"], "amount": tier["amount"],
            "no_show_recorded": ghost_noted, "announcement": announcement}


@router.post(
    "/web/group/{group_token}/dues/game/{rollcall_id}/penalties",
    summary="Save the penalties of an unsettled game for several people at once, in one group post (admin only)",
)
async def game_penalties(
    rollcall_id: int,
    body: DuesGamePenaltiesRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    async with _mgr.get_chat_write_lock(chat_id):
        dues_svc.game_preview(chat_id, rollcall_id)   # this group's, ended, unsettled
        wanted = []
        for p in body.people:
            if p.user_id is None and not p.proxy_name:
                raise HTTPException(status_code=422, detail="Say who the penalty is for.")
            # Nobody is looked up to take one off: they may have left since.
            who = (_penalty_person(chat_id, rollcall_id, p.user_id, p.proxy_name) if p.tier_name else
                   {"_identity": p.user_id if p.user_id is not None else p.proxy_name,
                    "member_name": p.proxy_name or str(p.user_id)})
            wanted.append((who, p.tier_name))
        res = dues_svc.save_penalties(chat_id, rollcall_id, wanted, actor_uid, _actor_name(chat_id, actor_uid))
    from handlers.penalty_panel import error_lines, post_penalties
    if res["announcement"]:
        try:        # one post per game, added to when it's corrected
            await post_penalties(chat_id, rollcall_id, res["announcement"])
        except Exception:
            log.exception("penalties post failed for chat %s — group history is missing it", chat_id)
    elif res["errors"]:
        raise res["errors"][0][1]
    return {"charged": sum(len(names) for _t, names in res["added"]), "removed": len(res["removed"]),
            "no_shows": len(res["no_shows"]), "errors": error_lines(chat_id, res["errors"])}


@router.post(
    "/web/group/{group_token}/dues/game/{rollcall_id}/penalty/remove",
    summary="Take a penalty off an unsettled game (admin only)",
)
async def game_penalty_remove(
    rollcall_id: int,
    body: DuesGamePenaltyRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    if body.user_id is None and not body.proxy_name:
        raise HTTPException(status_code=422, detail="Say whose penalty to remove.")
    async with _mgr.get_chat_write_lock(chat_id):
        result = dues_svc.drop_penalty(
            chat_id, rollcall_id, body.tier_name, body.user_id, body.proxy_name or str(body.user_id),
            actor_uid, _actor_name(chat_id, actor_uid))
    from utils.text import esc_md
    await _announce(chat_id, f"↩️ Penalty *{esc_md(result['tier_name'])}* taken off: {esc_md(result['member_name'])}")
    return result


@router.post(
    "/web/group/{group_token}/dues/game/{rollcall_id}/collector",
    summary="Pick the collector for an unsettled game (admin only)",
)
async def game_collector(
    rollcall_id: int,
    body: DuesGameCollectorRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    async with _mgr.get_chat_write_lock(chat_id):
        dues_svc.game_preview(chat_id, rollcall_id)
        ident, name = _in_player_identity(rollcall_id, body.user_id, None)
        import money as _m
        # Only for a NEW collector: ticking "paid the ground" must not put an
        # old address back over the one given for this game.
        current = (_db.get_rollcall_in_chat(rollcall_id, chat_id) or {}).get("collector_uid")
        remembered = (_db.get_last_collector_upi(chat_id, ident)
                      if ident != current and _m.upi_ok(chat_id) else None)
        upi = remembered
        if body.upi is not None:
            upi = dues_svc._payment_handle(chat_id, body.upi, "ravi@okbank") if body.upi.strip() else ""
        # Not posted here, as on Telegram's card: the settled game's post
        # names the collector and where to pay.
        return dues_svc.set_collector(
            chat_id, name, body.paid_ground, actor_uid, _actor_name(chat_id, actor_uid),
            rollcall_id=rollcall_id, known_identity=ident, collector_upi=upi)


@router.post(
    "/web/group/{group_token}/dues/game/{rollcall_id}/dismiss",
    summary="Take a game nobody was IN for off the to-settle list (admin only) — Telegram's 🗑 Cancel this game",
)
async def game_dismiss(
    rollcall_id: int,
    body: DuesEnableRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    async with _mgr.get_chat_write_lock(chat_id):
        p = dues_svc.game_preview(chat_id, rollcall_id)
        if p["in_count"]:
            raise HTTPException(status_code=409, detail="Players were IN for this game — settle it instead.")
        result = dues_svc.close_empty_game(chat_id, rollcall_id, actor_uid, _actor_name(chat_id, actor_uid))
    await _announce(chat_id, result.get("announcement"))
    if not is_local_chat(chat_id):
        try:
            from handlers.dues import _clear_settle_nudge
            await _clear_settle_nudge(chat_id, rollcall_id)
        except Exception:
            log.exception("settle reminder unpin after web dismiss failed for chat %s", chat_id)
    return {"rollcall_id": rollcall_id, "announcement": result.get("announcement")}


@router.get(
    "/web/group/{group_token}/dues/closures",
    summary="Recently settled games, newest first — for reversing one (admin only)",
)
async def closures(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    await _require_admin(chat_id, id_token)
    out = []
    for n in range(10):
        c = _db.get_nth_game_closure(chat_id, n)
        if c is None:
            break
        out.append({"rollcall_id": c["rollcall_id"], "title": dues_svc.game_name(chat_id, c.get("title"), c["rollcall_id"]),
                    "per_head": c.get("per_head") or 0, "in_count": c.get("in_count") or 0,
                    "collector_name": dues_svc.collector_label(chat_id, c),
                    "paid_to": dues_svc.game_addresses(chat_id, c)["game"],
                    "closed_at": str(c.get("closed_at") or c.get("created_at") or "")[:16] or None})
    return {"closures": out}


@router.post(
    "/web/group/{group_token}/dues/add-adhoc",
    summary="Charge a late joiner the last game's per-head fee (admin only)",
)
async def add_adhoc(
    body: DuesAddAdhocRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)

    async with _mgr.get_chat_write_lock(chat_id):
        known = None
        if body.user_id is not None or body.proxy_name:
            game = body.rollcall_id or (_db.get_latest_game_closure(chat_id) or {}).get("rollcall_id")
            closure = _db.get_game_closure(game) if game else None
            if not closure or int(closure["chat_id"]) != chat_id:
                raise HTTPException(status_code=404, detail="That game isn't settled in this group.")
            who = _penalty_person(chat_id, game, body.user_id, body.proxy_name)
            known = who["_identity"]
        result = dues_svc.add_adhoc(chat_id, body.member_name, actor_uid, actor_name,
                                    rollcall_id=body.rollcall_id, known_identity=known,
                                    new_name=body.new_name if known is None else None)
    await _announce(chat_id, result.get("announcement"))
    return result


@router.get(
    "/web/group/{group_token}/dues/game/{rollcall_id}/addable",
    summary="Who can be added to a settled game — not IN, not charged for it (admin only)",
)
async def game_addable(
    group_token: str = Path(...),
    rollcall_id: int = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    await _require_admin(chat_id, id_token)
    closure = _db.get_game_closure(rollcall_id)
    if not closure or int(closure["chat_id"]) != chat_id:
        raise HTTPException(status_code=404, detail="That game isn't settled in this group.")
    return {"per_head": closure["per_head"], "people": [
        {"user_id": o["user_id"], "member_name": o["member_name"], "label": o["label"],
         "guest": o["user_id"] is None} for o in dues_svc.adhoc_addable(chat_id, rollcall_id)]}


@router.post(
    "/web/group/{group_token}/dues/set-collector",
    summary="Designate a collector for the current or last game (admin only)",
)
async def set_collector(
    body: DuesSetCollectorRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)

    async with _mgr.get_chat_write_lock(chat_id):
        result = dues_svc.set_collector(
            chat_id, body.member_name, body.paid_ground, actor_uid, actor_name
        )
    # Collector changes who may run /mark_paid — the group must see it,
    # same as the Telegram /set_collector command announces.
    await _announce(chat_id, result.get("announcement"))
    return result


# ── Fund management ───────────────────────────────────────────────────────────

@router.post(
    "/web/group/{group_token}/dues/fund/expense",
    summary="Log a fund expense, e.g. new shuttles (admin only)",
)
async def log_expense(
    body: DuesFundExpenseRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)

    async with _mgr.get_chat_write_lock(chat_id):
        result = dues_svc.log_expense(chat_id, body.amount, body.description, actor_uid, actor_name)
    await _announce(chat_id, result.get("announcement"))
    return result


@router.post(
    "/web/group/{group_token}/dues/fund/topup",
    summary="Manually add money to the group fund (admin only)",
)
async def fund_topup(
    body: DuesFundTopupRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)

    async with _mgr.get_chat_write_lock(chat_id):
        result = dues_svc.fund_topup(chat_id, body.amount, body.description, actor_uid, actor_name)
    await _announce(chat_id, result.get("announcement"))
    return result


# ── Penalty tier management ───────────────────────────────────────────────────

@router.put(
    "/web/group/{group_token}/dues/tiers/{tier_name}",
    summary="Add or update a penalty tier (admin only)",
)
async def upsert_tier(
    body: DuesUpsertTierRequest,
    group_token: str = Path(...),
    tier_name: str = Path(..., description="Tier name, e.g. 'late_short' or 'ditch'"),
) -> dict:
    chat = _resolve_chat(group_token)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)

    result = dues_svc.add_penalty_tier(
        chat_id, tier_name, body.amount, body.description, actor_uid, actor_name,
        late_minutes_threshold=body.late_minutes_threshold, is_ditch=body.is_ditch,
    )
    # What a late or missing player pays is the group's business, as on Telegram.
    await _announce(chat_id, result["announcement"])
    return result


@router.delete(
    "/web/group/{group_token}/dues/tiers/{tier_name}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a penalty tier (admin only)",
)
async def delete_tier(
    group_token: str = Path(...),
    tier_name: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> None:
    chat = _resolve_chat(group_token)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, id_token)
    actor_name = _actor_name(chat_id, actor_uid)

    result = dues_svc.remove_penalty_tier(chat_id, tier_name, actor_uid, actor_name)
    await _announce(chat_id, result["announcement"])


# ── Settings ──────────────────────────────────────────────────────────────────

@router.patch(
    "/web/group/{group_token}/dues/settings",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Update dues settings — UPI VPA and/or rounding step (admin only)",
)
async def update_settings(
    body: DuesSettingsPatchRequest,
    group_token: str = Path(...),
) -> None:
    chat = _resolve_chat(group_token)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)

    if body.currency is not None:
        # First, so a step/handle in the same request is read in the new currency.
        dues_svc.set_currency(chat_id, body.currency, actor_uid, actor_name)
    # Where money goes, and who collects it, is told to the group (as
    # /set_upi does) — only when it changed: the form sends every field.
    now = dues_svc.get_dues_settings(chat_id)
    said = []
    if body.upi_vpa is not None and (body.upi_settled_too or body.upi_vpa.strip() != (now.get("upi_vpa") or "")):
        said.append(dues_svc.set_upi(chat_id, body.upi_vpa, actor_uid, actor_name,
                                     settled_too=body.upi_settled_too)["announcement"])
    if body.treasury_upi is not None and body.treasury_upi.strip() != (now.get("treasury_upi") or ""):
        r = (dues_svc.set_treasury_upi(chat_id, body.treasury_upi, actor_uid, actor_name)
             if body.treasury_upi.strip() else dues_svc.clear_treasury_upi(chat_id, actor_uid, actor_name))
        said.append(r["announcement"])
    if body.collector_rotation is not None and body.collector_rotation != now.get("collector_rotation"):
        said.append(dues_svc.set_collector_rotation(chat_id, body.collector_rotation)["announcement"])
        _db.log_admin_action(chat_id, actor_uid, actor_name, "collector_rotation",
                             details="on" if body.collector_rotation else "off")
    for what, on in (("nudge", body.weekly_nudge), ("report", body.weekly_report)):
        if on is not None and on != now.get(f"weekly_{what}"):
            dues_svc.set_weekly(chat_id, what, on, actor_uid, actor_name)
    from services import dues_record
    if body.dues_record is not None and body.dues_record != dues_record.is_on(chat_id):
        dues_record.set_on(chat_id, body.dues_record, actor_uid, actor_name)
    if body.dues_record_email is not None:
        dues_record.set_mail(chat_id, actor_uid, body.dues_record_email)
    if body.dues_round_step is not None:
        dues_svc.set_round_step(chat_id, body.dues_round_step, actor_uid, actor_name)
    if body.dues_self_paid_mode is not None:
        mode = body.dues_self_paid_mode
        if mode not in ("auto", "off"):
            raise HTTPException(status_code=422, detail="dues_self_paid_mode must be 'auto' or 'off'")
        _db.update_chat_settings(chat_id, dues_self_paid_mode=mode)
        _db.log_admin_action(chat_id, actor_uid, actor_name, "set_dues_self_paid_mode", details=mode)
    if said:
        await _announce(chat_id, "\n".join(said))


# ── Reminder, export, import, new season ──────────────────────────────────────

@router.post(
    "/web/group/{group_token}/dues/remind",
    summary="Remind everyone who owes, now: one group post that tags them (admin only)",
)
async def remind_now(
    body: DuesEnableRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    await _require_admin(chat_id, body.id_token)
    from handlers.dues import reminded_text, send_dues_reminder
    r = await send_dues_reminder(chat_id)
    if r["hours_ago"] is not None:
        raise HTTPException(status_code=409, detail=reminded_text(r["hours_ago"]))
    return {"reminded": r["owed"] if r["sent"] else 0}


@router.get(
    "/web/group/{group_token}/dues/export",
    summary="All balances as a CSV file (admin only)",
)
async def export_csv(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> Response:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    await _require_admin(chat_id, id_token)
    return Response(dues_svc.dues_export_csv(chat_id), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="dues.csv"',
                             "Cache-Control": "no-store"})


@router.get(
    "/web/group/{group_token}/dues/record",
    summary="The dues record: every balance, entry and game as one CSV file (admin only)",
)
async def record_csv(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> Response:
    chat = _resolve_chat(group_token)
    chat_id = int(chat["chat_id"])          # also with dues off: the money is still on record
    await _require_admin(chat_id, id_token)
    from services import dues_record
    return Response(dues_record.build(chat_id).encode("utf-8-sig"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="dues-record.csv"',
                             "Cache-Control": "no-store"})


@router.post(
    "/web/group/{group_token}/dues/import",
    summary="Add old balances, one '<name> <amount> [reason]' per line (admin only)",
)
async def import_balances(
    body: DuesImportRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)
    async with _mgr.get_chat_write_lock(chat_id):
        result = dues_svc.import_dues(chat_id, body.text, actor_uid, actor_name, preview=body.preview,
                                      check=body.check, pay_to=body.pay_to)
    await _announce(chat_id, result.get("announcement"))
    return result


@router.get(
    "/web/group/{group_token}/dues/new-season",
    summary="What closing the season would clear; refused while a game is unsettled (admin only)",
)
async def season_preview(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    await _require_admin(chat_id, id_token)
    p = dues_svc.new_season_preview(chat_id)
    return {k: p[k] for k in ("members", "owed_total", "credit_total", "fund_balance")}


@router.post(
    "/web/group/{group_token}/dues/new-season",
    summary="Close the season: every balance to zero, history kept (admin only)",
)
async def close_season(
    body: DuesNewSeasonRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = await _require_admin(chat_id, body.id_token)
    actor_name = _actor_name(chat_id, actor_uid)
    async with _mgr.get_chat_write_lock(chat_id):
        result = dues_svc.new_season(chat_id, body.zero_fund, actor_uid, actor_name)
    await _announce(chat_id, result["announcement"])
    return result


# ── Member self-paid ──────────────────────────────────────────────────────────

@router.post(
    "/web/group/{group_token}/dues/self-paid",
    summary="Member self-reports a payment — auto-trust mode only. Capped at outstanding balance.",
)
async def self_paid(
    body: DuesSelfPaidRequest,
    group_token: str = Path(...),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    actor_uid = _require_identity(body.id_token, chat_id)

    settings = dues_svc.get_dues_settings(chat_id)
    if (settings.get("dues_self_paid_mode") or "auto") == "off":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Self-reported payments are disabled for this group. Ask an admin to record your payment.",
        )

    actor_name = _actor_name(chat_id, actor_uid)
    async with _mgr.get_chat_write_lock(chat_id):
        # Resolve the member's own balance by user_id
        if dues_svc.my_dues(chat_id, actor_uid)["balance"] <= 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="You have no outstanding dues.",
            )
        result = mine.record(chat_id, actor_uid, actor_name, "web", body.game, amount=body.amount)
    await _post_payment(chat_id, result)
    return result


# ── Close-game preview ────────────────────────────────────────────────────────

@router.get(
    "/web/group/{group_token}/dues/close-preview",
    response_model=DuesClosePreviewResponse,
    summary="Preview per-head math for the next closeable game without writing (admin only)",
)
async def close_preview(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
    subsidy: int = Query(0, ge=0),
) -> DuesClosePreviewResponse:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    await _require_admin(chat_id, id_token)

    result = dues_svc.close_preview(chat_id)
    if not result.get("available"):
        return DuesClosePreviewResponse(available=False)

    # Re-compute with the requested subsidy so the UI can show live preview
    if subsidy > 0 and result["in_count"] > 0 and result["ground_cost"] > 0:
        settings = dues_svc.get_dues_settings(chat_id)
        capped_subsidy = min(subsidy, result["fund_balance"], result["ground_cost"])
        per_head, remainder = dues_svc.compute_shares(
            result["ground_cost"], capped_subsidy, result["in_count"],
            settings["dues_round_step"],
        )
        result["per_head"] = per_head
        result["remainder"] = remainder

    return DuesClosePreviewResponse(**result)


# ── QR code ───────────────────────────────────────────────────────────────────
# dues_qr is loaded via a plain <img src=...> tag, which cannot carry a
# custom header — so unlike every other route in this file, it stays on a
# query param. To avoid putting the long-lived (30-day) id_token itself in
# that URL, the frontend first calls qr_token (header-authenticated, like
# everything else) to mint a short-lived token scoped to nothing but
# fetching this one image, then embeds THAT in the <img src>.

_QR_TOKEN_SCOPE = "dues_qr"


def _qr_scope(chat_id: int) -> str:
    # Bound to the group as well as the purpose. A bare "dues_qr" scope let a
    # token minted in group A fetch group B's QR, i.e. B's UPI address —
    # the same "proof in one chat is proof everywhere" shape as /weblogin.
    return f"{_QR_TOKEN_SCOPE}:{int(chat_id)}"


@router.get(
    "/web/group/{group_token}/dues/qr-token",
    summary="Mint a short-lived token for the QR image URL (any verified member)",
)
async def dues_qr_token(
    group_token: str = Path(...),
    id_token: Optional[str] = Depends(identity_from_header),
) -> dict:
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    user_id = _require_identity(id_token, int(chat["chat_id"]))
    from api.identity import issue_scoped_token
    # Scoped, not a generic identity token — this token is embedded in the
    # <img src> URL (browser history / access logs), so it must only be
    # usable for this one image fetch, not as a bearer credential for any
    # other identity-gated endpoint during its 5-minute life.
    return {"token": issue_scoped_token(user_id, _qr_scope(chat["chat_id"]), ttl_seconds=300)}


@router.get(
    "/web/group/{group_token}/dues/qr",
    summary="UPI QR code PNG for the group VPA (any verified member)",
    # response_class=None used to be tolerated but now trips
    # "A response class is needed to generate OpenAPI" during schema
    # generation. The handler returns image/png bytes, so declare it.
    response_class=Response,
    # Returns raw PNG bytes. The `-> "Response"` annotation below is a STRING,
    # and Response is imported inside the function body, so it can never be
    # resolved at module scope — without response_model=None, FastAPI tries to
    # build a pydantic model from that unresolvable ForwardRef and OpenAPI
    # generation dies with "TypeAdapter[...ForwardRef('Response')...] is not
    # fully defined". Latent until the schema was first generated.
    response_model=None,
)
async def dues_qr(
    group_token: str = Path(...),
    id_token: str = Query(...),
    amount: int = Query(0, ge=0),
    payee: int = Query(0, ge=0, description="Which of the member's payees (their order in /dues/my)"),
    game: Optional[int] = Query(None, ge=0, description="Only this game's payees (games[].payees in /dues/my)"),
) -> "Response":
    from fastapi.responses import Response as _Resp
    chat = _resolve_chat(group_token)
    _require_dues(chat)
    chat_id = int(chat["chat_id"])
    user_id = require_scoped_identity(id_token, _qr_scope(chat_id))

    import money as _money
    if not _money.upi_ok(chat_id):
        raise HTTPException(status_code=404, detail="QR codes are for UPI (INR) groups.")
    # The same payee the card's text and Pay link name — a QR paying someone
    # else is worse than no QR. The page may be out of date (paid meanwhile, a
    # picture loaded late): then who and how much no longer go together.
    owed = mine.owed(chat_id, user_id, game)
    if owed or game is not None:
        if payee >= len(owed) or amount and owed[payee]["amount"] != amount:
            raise HTTPException(status_code=409, detail="The amounts changed. Refresh the page.")
        vpa = owed[payee]["upi"]
    else:
        vpa = dues_svc.pay_to(chat_id, user_id)["handle"]
    if not vpa:
        raise HTTPException(status_code=404, detail="UPI VPA not configured. Ask an admin to run /set_upi.")

    try:
        from utils.card_gen import qr_png
        # qr_png returns a BytesIO (it feeds bot.send_photo elsewhere). Response
        # renders `str`/`bytes` only, so handing it the buffer raised
        # AttributeError: '_io.BytesIO' object has no attribute 'encode' AFTER
        # the try block — a 500 on every QR load, not the curated 500 below.
        png_bytes = qr_png(vpa, _money.number(chat_id, amount) if amount > 0 else None).getvalue()
    except Exception:
        log.exception("QR generation failed for chat %s", chat_id)
        raise HTTPException(status_code=500, detail="QR generation failed")

    return _Resp(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )
