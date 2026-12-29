"""Telegram's live messages follow the data, whoever changed it.

Messages the bot keeps up to date in a group — the rollcall panel, team
sheets, the /dues message, the dues reminder, "Who still owes", the penalty panel, no-show review prompts — were
redrawn only by the code path that made a change. A change from another
surface (the web page, the partner API, another admin's /mark_paid, the
scheduler) left them showing old data until someone tapped them.

Every SYNC_SECONDS this compares each live message with the data:
  * panels: the text + buttons it would show now vs what it last showed
    (lifecycle._panel_drawn) — memory only, no database work;
  * everything else: only when the group's fingerprint (services/sync.chat_rev)
    moved since the last pass, then each view diffs its own content, so an
    unchanged message is never edited and nobody is pinged (edits only).
  * a review prompt whose game was reviewed elsewhere is closed.

Command replies (/stats …) are answers at a moment, not live views,
and are left as they were posted. Never runs under a chat lock (edits are
paced sends).
"""
import asyncio
import logging

SYNC_SECONDS = 5

_last_rev: dict = {}      # chat_id → chat_rev at the last pass
_in_flight: set = set()


def _chats_with_live_views() -> set:
    from bot_state import _panel_msg_ids
    from handlers import dues, dues_hub, payment_panel, penalty_panel
    from handlers.ghost import _review_msgs
    from handlers.teams import _live
    chats = {cid for (cid, _n) in list(_panel_msg_ids)}
    chats |= {cid for (cid, _r) in list(_live)}
    chats |= {cid for (cid, _m) in list(payment_panel._sessions)}
    chats |= {cid for (cid, _m) in list(dues_hub._views)}
    chats |= set(dues._reminders)
    chats |= {cid for (cid, _m) in list(penalty_panel._sessions)}
    chats |= {cid for (cid, _r) in list(_review_msgs)}
    return chats


async def _sync_panels(cid: int) -> None:
    from rollcall_manager import manager
    from bot_state import _panel_msg_ids
    from bot_state import markup_sig
    from handlers.lifecycle import _panel_drawn, _build_panel_text, _update_panel, get_status_keyboard
    from services.common import rc_db_id
    for i, rc in enumerate(list(manager.get_rollcalls(cid) or [])):
        number = i + 1
        if not (_panel_msg_ids.get((cid, number)) or getattr(rc, "panel_msg_id", None)):
            continue
        key = (cid, rc_db_id(rc))
        now = (_build_panel_text(rc, number), markup_sig(await get_status_keyboard(number, cid)))
        drawn = _panel_drawn.get(key)
        if drawn is None:
            _panel_drawn[key] = now      # first look since boot: drawn from the same data
        elif drawn != now:
            await _update_panel(cid, number, rc)


async def sync_chat(cid: int) -> None:
    """One pass over one chat's live messages."""
    from identity_space import is_local_chat
    if is_local_chat(cid):
        return
    from services import sync as sync_svc
    from handlers import dues, dues_hub, payment_panel, penalty_panel
    from handlers.ghost import close_finished_reviews, _review_msgs
    from handlers.teams import _live, refresh_sheets
    await _sync_panels(cid)
    await payment_panel.close_past(cid)
    has_other = (any(k[0] == cid for k in list(_live))
                 or any(k[0] == cid for k in list(payment_panel._sessions))
                 or any(k[0] == cid for k in list(dues_hub._views))
                 or cid in dues._reminders
                 or any(k[0] == cid for k in list(penalty_panel._sessions))
                 or any(k[0] == cid for k in list(_review_msgs)))
    if not has_other:
        _last_rev.pop(cid, None)
        return                           # panels only: compared in memory above
    rev = sync_svc.chat_rev(cid)
    if _last_rev.get(cid) == rev:
        return
    # The first look compares too (each view knows what it last drew): a
    # change made between posting a message and this pass was otherwise taken
    # as the starting point and never drawn.
    _last_rev[cid] = rev
    for (c, rc_id) in [k for k in list(_live) if k[0] == cid]:
        await refresh_sheets(c, rc_id)
    await dues_hub.sync_views(cid)
    await payment_panel.sync_panels(cid)
    await dues.sync_reminder(cid)
    await penalty_panel.sync_panels(cid)
    await close_finished_reviews(cid)


async def _guarded(cid: int) -> None:
    try:
        await sync_chat(cid)
    except Exception:
        logging.exception("[live_sync] chat %s", cid)
    finally:
        _in_flight.discard(cid)


async def live_sync_loop(interval: float = SYNC_SECONDS) -> None:
    from utils.tasks import spawn
    try:
        from handlers.payment_panel import restore_posts
        restore_posts()
        from handlers.dues import restore_reminders
        restore_reminders()
    except Exception:
        logging.exception("[live_sync] settled-game posts not picked up again")
    while True:
        try:
            for cid in _chats_with_live_views():
                if cid in _in_flight:
                    continue             # a slow (paced) pass for this chat is still running
                _in_flight.add(cid)
                spawn(_guarded(cid))
        except Exception:
            logging.exception("[live_sync] pass failed")
        await asyncio.sleep(interval)
