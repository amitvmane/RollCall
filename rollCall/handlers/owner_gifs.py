"""
/gifs — the bot owner picks the GIFs the post-game tag post rides on
(services/tag_gifs): ONE list for late players and no-shows alike; each
post gets one GIF at random from the switched-on ones.

  • Send the bot a GIF in a private chat → "✅ Add / ✖ Don't add".
  • /gifs → the list; 👁 preview, ⏸ switch off / ▶ on, 🗑 remove.
  • /gifs add <https link> [name] → checked by sending it to you first: a
    link Telegram can't use is never added.

Owner only (config.ADMINS), private chat only — the list applies to every
group, so it's never managed from inside one.
"""
import logging

from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

from bot_state import bot, reply_error, safe_edit_text, safe_edit_markup
from exceptions import incorrectParameter, insufficientPermissions, parameterMissing
from services import tag_gifs

# (owner id, prompt message id) → {file_id, label} of a GIF waiting for "add?".
_pending: dict = {}
_PENDING_MAX = 50
# Words from the two-list days ("/gifs add noshow <link>") still accepted.
_OLD_KIND_WORDS = {"late", "noshow", "no-show", "ghost", "ghosts", "missing"}


def _cmd(text) -> str:
    return (text or "").strip().split()[0].split("@")[0].lower() if (text or "").strip() else ""


def _view():
    gifs = tag_gifs.listing()
    on = sum(1 for e in gifs if e.get("on"))
    lines = ["🎞 Tag-post GIFs — one is picked at random for every group's post after the "
             "game review (late players and no-shows alike).",
             f"{on} switched on of {len(gifs)}. None on → the post is plain text.", ""]
    for e in gifs:
        lines.append(f"{'✅' if e.get('on') else '⏸'} #{e['id']} {tag_gifs.name(e)}")
    if not gifs:
        lines.append("No GIFs yet.")
    lines.append("")
    lines.append("➕ Send me a GIF here to add it, or /gifs add <https link> [name].")
    kb = InlineKeyboardMarkup(row_width=3)
    for e in gifs:
        kb.row(
            InlineKeyboardButton(f"👁 #{e['id']}", callback_data=f"gifs:p:{e['id']}"),
            InlineKeyboardButton("⏸ Switch off" if e.get("on") else "▶ Switch on", callback_data=f"gifs:t:{e['id']}"),
            InlineKeyboardButton("🗑 Remove", callback_data=f"gifs:d:{e['id']}"),
        )
    return "\n".join(lines), kb


def _require_owner_private(user_id: int, chat_type: str) -> None:
    if not tag_gifs.is_owner(user_id):
        raise insufficientPermissions("Only the bot owner can choose the tag-post GIFs.")
    if chat_type != "private":
        raise incorrectParameter("Manage the GIFs in a private chat with me — open me and send /gifs.")


@bot.message_handler(func=lambda m: _cmd(m.text) == "/gifs")
async def gifs_cmd(message):
    try:
        uid = message.from_user.id
        _require_owner_private(uid, message.chat.type)
        parts = (message.text or "").split()
        if len(parts) >= 2 and parts[1].lower() == "add":
            args = parts[2:]
            if args and args[0].lower() in _OLD_KIND_WORDS:
                args = args[1:]
            if not args:
                raise parameterMissing("Usage: /gifs add <https link> [name]")
            ref = tag_gifs.check_ref(args[0])
            label = " ".join(args[1:])
            try:
                await bot.send_animation(message.chat.id, ref, caption="👁 Preview — checking Telegram can use it…")
            except Exception as exc:
                raise incorrectParameter(tag_gifs.preview_failed_reason(exc))
            e = tag_gifs.add(ref, label, uid)
            await bot.send_message(message.chat.id, f"✅ Added as #{e['id']}.")
            return
        text, kb = _view()
        await bot.send_message(message.chat.id, text, reply_markup=kb)
    except Exception as e:
        await reply_error(message, e)


def _is_owner_gif(m) -> bool:
    return (getattr(m, "chat", None) is not None and m.chat.type == "private"
            and m.from_user is not None and tag_gifs.is_owner(m.from_user.id)
            and getattr(m, "animation", None) is not None)


@bot.message_handler(content_types=["animation"], func=_is_owner_gif)
async def owner_sent_gif(message):
    """The owner sent a GIF in private: offer to add it."""
    try:
        file_id = message.animation.file_id
        # Sent bare, then given its buttons: the buttons carry this
        # message's own id (the key to the waiting GIF).
        sent = await bot.send_message(message.chat.id, "🎞 Add this GIF to the tag-post GIFs?")
        mid = getattr(sent, "message_id", None)
        while len(_pending) >= _PENDING_MAX:
            _pending.pop(next(iter(_pending)))
        _pending[(message.from_user.id, mid)] = {"file_id": file_id,
                                                 "label": (message.caption or "").strip()[:60]}
        kb = InlineKeyboardMarkup(row_width=2)
        kb.add(InlineKeyboardButton("✅ Add", callback_data=f"gifadd:y:{mid}"),
               InlineKeyboardButton("✖ Don't add", callback_data=f"gifadd:x:{mid}"))
        await safe_edit_markup(message.chat.id, mid, kb)
    except Exception as e:
        await reply_error(message, e)


@bot.callback_query_handler(func=lambda c: c.data and (c.data.startswith("gifs:") or c.data.startswith("gifadd:")))
async def gifs_callback(call):
    try:
        uid = call.from_user.id
        cid = call.message.chat.id
        mid = call.message.message_id
        if not tag_gifs.is_owner(uid):
            await bot.answer_callback_query(call.id, "⛔ Only the bot owner can change the GIFs.", show_alert=True)
            return
        parts = call.data.split(":")
        if parts[0] == "gifadd":
            choice, prompt = parts[1], int(parts[2])
            pend = _pending.pop((uid, prompt), None)
            if choice == "x" or pend is None:
                await bot.answer_callback_query(call.id, "Not added." if choice == "x" else
                                                "That GIF expired — send it again.")
                await safe_edit_text(cid, mid, "✖ Not added." if choice == "x" else "⌛ Send the GIF again to add it.")
                return
            e = tag_gifs.add(pend["file_id"], pend["label"], uid)
            await bot.answer_callback_query(call.id, "✅ Added")
            await safe_edit_text(cid, mid, f"✅ Added as #{e['id']}. /gifs to see the list.")
            return
        action = parts[1]
        if action == "p":
            e = tag_gifs.get(int(parts[2]))
            await bot.answer_callback_query(call.id)
            try:
                await bot.send_animation(cid, e["ref"], caption=f"👁 #{e['id']} {tag_gifs.name(e)}")
            except Exception:
                logging.warning("GIF #%s preview failed", e["id"])
                await bot.send_message(cid, f"⚠️ Telegram can't show #{e['id']} any more — remove it?")
            return
        if action == "t":
            cur = tag_gifs.get(int(parts[2]))
            tag_gifs.set_on(cur["id"], not cur.get("on"))
        elif action == "d":
            tag_gifs.remove(int(parts[2]))
        elif action != "h":
            await bot.answer_callback_query(call.id)
            return
        text, kb = _view()
        await bot.answer_callback_query(call.id)
        await safe_edit_text(cid, mid, text)
        await safe_edit_markup(cid, mid, kb)
    except Exception as exc:
        logging.exception("gifs_callback error")
        await reply_error(call.message, exc)
