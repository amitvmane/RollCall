"""
How a REST route names a rollcall: by its permanent id.

The display number (#1, #2, #3) is a position: when an earlier rollcall ends
or is cancelled, every later one renumbers. A caller who read "#2" and then
acted on "#2" could land on a different rollcall. So every rollcall route is

    /chats/{chat_id}/rollcalls/by-id/{rollcall_id}/...

The old number paths (/rollcalls/{rc_number}/...) were deprecated on
2026-11-26 and removed on 2026-12-02 (the owner brought the 2027-03-01 sunset
forward). Any call to one now gets 410 Gone naming the by-id path
(`number_path_gone` in api/main.py), not a bare 404.

`rollcall_ref` turns the path into an `RcRef`; handlers re-find the rollcall
BY ID inside the chat write lock (`index_now`), so a call can only act on the
rollcall it named. Every response carries `X-Rollcall-Id`.
"""

from dataclasses import dataclass
from fastapi import Depends, HTTPException, Path, Request, Response

from services.common import find_rollcall_index


@dataclass
class RcRef:
    chat_id: int
    rollcall_id: int
    number_at_request: int     # 1-based display number when the request arrived

    def index_now(self) -> int:
        """0-based position of this rollcall NOW. Call inside the chat lock."""
        idx = find_rollcall_index(self.chat_id, self.rollcall_id)
        if idx is None:
            from exceptions import rollCallNotStarted
            raise rollCallNotStarted("That rollcall has ended or doesn't exist in this chat.")
        return idx

    def number_now(self) -> int:
        """1-based number for display/mirroring after the action; falls back
        to the number at request time if the rollcall has since closed."""
        idx = find_rollcall_index(self.chat_id, self.rollcall_id)
        return idx + 1 if idx is not None else self.number_at_request


REMOVED_ON = "2026-12-02"
_ID_DOC = "Permanent rollcall id (the `id` field of every rollcall response)"


def _by_id(rollcall_id: int = Path(..., ge=1, description=_ID_DOC)) -> int:
    return rollcall_id


# Route-level dependency: declares, validates and documents the path param.
BY_ID = [Depends(_by_id)]


async def rollcall_ref(request: Request, response: Response,
                       chat_id: int = Path(..., description="Chat id")) -> RcRef:
    from rollcall_manager import manager
    from exceptions import rollCallNotStarted
    # The route-level Path(ge=1) dependency documents the parameter, but its
    # validation error is only reported after every dependency has run — so
    # this one checks too, rather than answering first with a 404.
    raw = request.path_params.get("rollcall_id")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 0
    if value < 1:
        raise HTTPException(status_code=422, detail="The rollcall in the path must be a positive integer.")
    idx = find_rollcall_index(chat_id, value, manager)
    if idx is None:
        # Also what a rollcall of ANOTHER chat looks like: ids are global,
        # so the chat in the path must own it.
        raise rollCallNotStarted("No open rollcall with that id in this chat.")
    response.headers["X-Rollcall-Id"] = str(value)
    return RcRef(chat_id, value, idx + 1)


def by_id(router_method, path: str, **kwargs):
    """Register a rollcall route on its by-id path.

        @by_id(router.post, "/chats/{chat_id}/rollcalls/by-id/{rollcall_id}/votes", ...)
        async def cast_vote(..., ref: RcRef = Depends(rollcall_ref)): ...
    """
    def deco(fn):
        assert "/rollcalls/by-id/{rollcall_id}" in path, path
        router_method(path, dependencies=BY_ID, **kwargs)(fn)
        return fn
    return deco
