"""
Vote routes — POST a vote (in/out/maybe) on a rollcall.

The route dispatches to the appropriate service based on the `vote` field
in the request body, returning a uniform VoteResponse. This keeps the URL
simple (no /vote-in, /vote-out, etc.) while still letting clients
explicitly express what they want.
"""

from fastapi import APIRouter, Depends, HTTPException, status

from services import voting as vote_svc

from api.auth import AuthedToken, require_scope
from api.rollcall_ref import RcRef, by_id, rollcall_ref
from api.schemas.votes import VoteRequest, VoteResponse
from api.telegram_mirror import mirror_panel_to_telegram, send_promotion_notification, send_vote_notification


router = APIRouter()


@by_id(router.post, "/chats/{chat_id}/rollcalls/by-id/{rollcall_id}/votes",
      response_model=VoteResponse, status_code=status.HTTP_201_CREATED,
      summary="Cast a vote (in/out/maybe) on a rollcall")
async def cast_vote(
    body: VoteRequest,
    _token: AuthedToken = Depends(require_scope("vote")),
    ref: RcRef = Depends(rollcall_ref),
) -> VoteResponse:
    chat_id = ref.chat_id
    # Self-service tokens (miniapp initData exchange) are bound to the
    # Telegram user who authenticated — they must not be able to vote as
    # someone else by putting a different user_id in the body, whether that's
    # another real Telegram id (int) or a fabricated proxy name (str) — proxy
    # adds are admin-only, same as /sif and routes/proxy_votes.py. Tokens with
    # no bound user (out-of-band service tokens) or the admin scope are
    # trusted to vote on behalf of others, same as proxy votes.
    if (
        "admin" not in _token.scopes
        and not _token.app_key
        and _token.issued_by_user_id is not None
        and body.user_id != _token.issued_by_user_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Token can only cast votes for its own issuing user",
        )

    # A partner app key votes for MEMBERS: an int id the group already knows.
    # Not a name (adding a guest is admin-only — routes/proxy_votes.py) and not
    # an invented id, which would plant a phantom member in the group.
    # Only CURRENT members: one who left, was removed or deleted their account
    # keeps a chat_members row (history), but an outside app must not vote
    # for them. And the name is the group's, not the partner's — a typo'd
    # first_name in a partner's payload must not rename a member.
    first_name, username = body.first_name, body.username
    if _token.app_key and "admin" not in _token.scopes:
        import db as _db
        info = _db.get_member_display_info(chat_id, body.user_id) if isinstance(body.user_id, int) else None
        if info is None or not _db.is_active_chat_member(chat_id, body.user_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="An app key votes for current members of this group only (guests need an admin key's proxy-votes)",
            )
        first_name = info.get("first_name") or first_name
        username = info.get("username") or username

    common_args = dict(
        chat_id=chat_id,
        user_id=body.user_id,
        first_name=first_name,
        username=username,
        comment=body.comment,
        # By id: the service resolves it inside the chat lock.
        rollcall_id=ref.rollcall_id,
    )

    if body.vote == "in":
        result = await vote_svc.vote_in(**common_args)
    elif body.vote == "out":
        result = await vote_svc.vote_out(**common_args)
    elif body.vote == "maybe":
        result = await vote_svc.vote_maybe(**common_args)
    else:
        # Pydantic's Literal validation should have caught this already;
        # defensive guard for the impossible case.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown vote choice: {body.vote!r}",
        )

    await send_vote_notification(chat_id, result["user"]["name"], body.vote, result)
    if result.get("promoted"):
        await send_promotion_notification(chat_id, [result["promoted"]], ref.number_now(), ref.rollcall_id)
    await mirror_panel_to_telegram(chat_id, ref.number_now(), rollcall_id=ref.rollcall_id)
    return VoteResponse(**result)
