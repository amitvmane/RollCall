"""
Best-effort Telegram panel mirror for web/REST actions.

Any route that mutates rollcall state should call mirror_panel_to_telegram()
after the mutation so the group chat stays in sync even when the action was
performed through the web UI or REST API rather than directly via the bot.

Calls are fully swallowed — a Telegram outage or rate-limit must never
cause a web action to fail. Errors are logged at WARNING so they appear in
production logs without being fatal.
"""
import logging


def _web_only(chat_id) -> bool:
    from identity_space import is_local_chat
    return is_local_chat(chat_id)


async def mirror_panel_to_telegram(
    chat_id: int,
    rc_number_1based: int,
    force_new: bool = False,
    rollcall_id: int | None = None,
) -> None:
    """Reflect a web/portal/REST rollcall action in the Telegram group chat.

    rollcall_id: the game that changed, by id. Its panel number is found
    NOW — a number worked out before the redraw goes stale if another
    rollcall closes in between (#2 becomes #1), and the wrong panel was
    redrawn while the changed one stayed behind the web."""
    if _web_only(chat_id):
        return   # no Telegram chat to mirror into — the web page is the group
    if rollcall_id is not None:
        try:
            from rollcall_manager import manager
            for i, rc in enumerate(manager.get_rollcalls(chat_id) or []):
                if getattr(rc, "id", None) == rollcall_id:
                    rc_number_1based = i + 1
                    break
        except Exception:
            logging.exception("[mirror] rollcall lookup failed chat=%s id=%s", chat_id, rollcall_id)
    try:
        from handlers.lifecycle import show_panel_for_rollcall
        logging.info(
            "[mirror] updating panel chat=%s rc=%s force_new=%s",
            chat_id, rc_number_1based, force_new,
        )
        await show_panel_for_rollcall(chat_id, rc_number_1based, force_new=force_new)
        logging.info("[mirror] panel updated ok chat=%s rc=%s", chat_id, rc_number_1based)
        if force_new:
            # force_new is how web/REST post a rollcall that just OPENED
            # (start, start-template) — the one-time "not set yet" note
            # follows its panel there exactly as after /src.
            from handlers.lifecycle import post_setup_note
            await post_setup_note(chat_id, rc_number_1based)
    except Exception:
        logging.warning(
            "[mirror] telegram panel update failed chat=%s rc=%s",
            chat_id, rc_number_1based, exc_info=True,
        )


async def send_event_notification(
    chat_id: int,
    text: str,
) -> None:
    """Send a plain-text event log message to the group (best-effort, never blocks).

    Used for admin actions that mutate state but don't have a panel to mirror
    (e.g. scheduling or cancelling a future rollcall).
    """
    if _web_only(chat_id):
        return   # no Telegram chat to mirror into — the web page is the group
    try:
        from bot_state import bot
        logging.info("[mirror] event notification chat=%s text=%r", chat_id, text)
        await bot.send_message(chat_id, text)
    except Exception:
        logging.warning(
            "[mirror] event notification failed chat=%s", chat_id, exc_info=True,
        )


async def send_vote_notification(
    chat_id: int,
    name: str,
    vote_type: str,
) -> None:
    """Send a brief vote-notification message to the group so the web vote
    is visible in chat history (just like the bot does for /in, /out, /maybe).

    vote_type is "in", "out", "maybe", or "waitlist" (an IN on a full game).
    """
    if _web_only(chat_id):
        return   # no Telegram chat to mirror into — the web page is the group
    try:
        from bot_state import bot
        from rollcall_manager import manager

        if manager.get_shh_mode(chat_id):
            return

        label = {"in": "IN", "out": "OUT", "maybe": "MAYBE",
                 "waitlist": "WAITING (game full)"}.get(vote_type, vote_type.upper())
        text = f"{name} → {label} (via 🌐 web)"
        logging.info("[mirror] sending vote notification chat=%s name=%s vote=%s", chat_id, name, vote_type)
        await bot.send_message(chat_id, text)   # paced below (chat_outbox)
        logging.info("[mirror] vote notification sent ok chat=%s", chat_id)
    except Exception:
        logging.warning(
            "[mirror] vote notification failed chat=%s name=%s",
            chat_id, name, exc_info=True,
        )


async def send_promotion_notification(
    chat_id: int,
    promoted: list,
    rc_number_1based: int,
) -> None:
    """Announce waitlist→IN promotions caused by a web/REST action.

    Web actions free IN slots exactly as bot commands do; without this the
    promoted member finds out only by re-opening the panel.
    """
    if not promoted:
        return
    try:
        from rollcall_manager import manager
        from handlers.promotion import announce_promotions

        rc = manager.get_rollcall(chat_id, rc_number_1based - 1)
        if rc is None:
            return
        await announce_promotions(chat_id, promoted, rc.title, rc_number_1based, rc)
    except Exception:
        logging.warning(
            "[mirror] promotion notification failed chat=%s rc=%s",
            chat_id, rc_number_1based, exc_info=True,
        )
