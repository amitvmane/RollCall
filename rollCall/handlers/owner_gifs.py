"""
/gifs — the bot owner picks the GIFs the post-game tag post rides on
(services/tag_gifs): ⏰ late and 👻 no-show lists.

  • Send the bot a GIF in a private chat → "Add to ⏰ Late / 👻 No-show".
  • /gifs → both lists; open one to preview (👁), switch off/on, or remove.
  • /gifs add <late|noshow> <https link> [name] → checked by sending it to
    you first: a link Telegram can't use is never added.

Owner only (config.ADMINS), private chat only — the lists apply to every
group, so they're never managed from inside one.
"""
import logging

from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

from bot_state import bot, reply_error, safe_edit_text, safe_edit_markup
from exceptions import incorrectParameter, insufficientPermissions, parameterMissing
from services import tag_gifs

# (owner id, prompt message id) → file_id of a GIF waiting for "which list?".
_pending: dict = {}
_PENDING_MAX = 50


def _cmd(text) -> str:
    return (text or "").strip().split()[0].split("@")[0].lower() if (text or "").strip() else ""


def _home():
    lists = tag_gifs.listing()
    lines = ["🎞 *Tag-post GIFs* — used in every group's post after the game review", ""]
    for k in tag_gifs.KINDS:
        on = sum(1 for e in lists[k] if e.get("on"))
        lines.append(f"{tag_gifs.KIND_LABEL[k]}: {on} on of {len(lists[k])}")
    lines.append("")
    lines.append("👻 No-show GIF when someone ghosted, else ⏰ late GIF when someone was late; "
                 "none switched on → a plain text post.")
    lines.append("")
    lines.append("➕ Send me a GIF here to add it, or `/gifs add noshow <https link> [name]`.")
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(*[InlineKeyboardButton(f"{tag_gifs.KIND_LABEL[k]} ({len(lists[k])})", callback_data=f"gifs:v:{k}")
             for k in tag_gifs.KINDS])
    return "\n".join(lines), kb


def _list(kind: str):
    entries = tag_gifs.listing()[kind]
    lines = [f"{tag_gifs.KIND_LABEL[kind]} GIFs"]
    if not entries:
        lines.append("\nNone yet — send me a GIF here and pick this list.")
    for e in entries:
        lines.append(f"{'✅' if e.get('on') else '⏸'} #{e['id']} {tag_gifs.name(e)}")
    kb = InlineKeyboardMarkup(row_width=3)
    for e in entries:
        kb.row(
            InlineKeyboardButton(f"👁 #{e['id']}", callback_data=f"gifs:p:{e['id']}"),
            InlineKeyboardButton("⏸ Switch off" if e.get("on") else "▶ Switch on", callback_data=f"gifs:t:{e['id']}"),
            InlineKeyboardButton("🗑 Remove", callback_data=f"gifs:d:{e['id']}"),
        )
    kb.row(InlineKeyboardButton("⬅ Back", callback_data="gifs:h"))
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
        parts = (message.text or "").split(maxsplit=4)
        if len(parts) >= 2 and parts[1].lower() == "add":
            if len(parts) < 4:
                raise parameterMissing("Usage: /gifs add <late|noshow> <https link> [name]")
            kind, ref = parts[2], parts[3]
            label = parts[4] if len(parts) > 4 else ""
            tag_gifs.kind_of(kind)                 # say "which list?" before sending anything
            ref = tag_gifs.check_ref(ref)
            try:
                await bot.send_animation(message.chat.id, ref, caption="👁 Preview — checking Telegram can use it…")
            except Exception as exc:
                raise incorrectParameter(tag_gifs.preview_failed_reason(exc))
            e = tag_gifs.add(kind, ref, label, uid)
            await bot.send_message(message.chat.id,
                                   f"✅ Added to {tag_gifs.KIND_LABEL[e['kind']]} as #{e['id']}.")
            return
        text, kb = _home()
        await bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=kb)
    except Exception as e:
        await reply_error(message, e)


def _is_owner_gif(m) -> bool:
    return (getattr(m, "chat", None) is not None and m.chat.type == "private"
            and m.from_user is not None and tag_gifs.is_owner(m.from_user.id)
            and getattr(m, "animation", None) is not None)


@bot.message_handler(content_types=["animation"], func=_is_owner_gif)
async def owner_sent_gif(message):
    """The owner sent a GIF in private: ask which list it goes in."""
    try:
        file_id = message.animation.file_id
        # Sent bare, then given its buttons: the buttons carry this
        # message's own id (the key to the waiting GIF).
        sent = await bot.send_message(message.chat.id, "🎞 Add this GIF to which list?")
        mid = getattr(sent, "message_id", None)
        kb = InlineKeyboardMarkup(row_width=2)
        while len(_pending) >= _PENDING_MAX:
            _pending.pop(next(iter(_pending)))
        _pending[(message.from_user.id, mid)] = {"file_id": file_id,
                                                 "label": (message.caption or "").strip()[:60]}
        kb.add(*[InlineKeyboardButton(tag_gifs.KIND_LABEL[k], callback_data=f"gifadd:{k}:{mid}")
                 for k in tag_gifs.KINDS])
        kb.add(InlineKeyboardButton("✖ Don't add", callback_data=f"gifadd:x:{mid}"))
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
            kind, prompt = parts[1], int(parts[2])
            pend = _pending.pop((uid, prompt), None)
            if kind == "x" or pend is None:
                await bot.answer_callback_query(call.id, "Not added." if kind == "x" else
                                                "That GIF expired — send it again.")
                await safe_edit_text(cid, mid, "✖ Not added." if kind == "x" else "⌛ Send the GIF again to add it.")
                return
            e = tag_gifs.add(kind, pend["file_id"], pend["label"], uid)
            await bot.answer_callback_query(call.id, "✅ Added")
            await safe_edit_text(cid, mid, f"✅ Added to {tag_gifs.KIND_LABEL[e['kind']]} as #{e['id']}. "
                                           "/gifs to see the lists.")
            return
        action = parts[1]
        if action == "h":
            text, kb = _home()
        elif action == "v":
            text, kb = _list(tag_gifs.kind_of(parts[2]))
        elif action == "p":
            e = tag_gifs.get(int(parts[2]))
            await bot.answer_callback_query(call.id)
            try:
                await bot.send_animation(cid, e["ref"], caption=f"👁 #{e['id']} {tag_gifs.name(e)}")
            except Exception:
                logging.warning("GIF #%s preview failed", e["id"])
                await bot.send_message(cid, f"⚠️ Telegram can't show #{e['id']} any more — remove it?")
            return
        elif action == "t":
            cur = tag_gifs.get(int(parts[2]))
            e = tag_gifs.set_on(cur["id"], not cur.get("on"))
            text, kb = _list(e["kind"])
        elif action == "d":
            e = tag_gifs.remove(int(parts[2]))
            text, kb = _list(e["kind"])
        else:
            await bot.answer_callback_query(call.id)
            return
        await bot.answer_callback_query(call.id)
        await safe_edit_text(cid, mid, text, parse_mode="Markdown" if action == "h" else None)
        await safe_edit_markup(cid, mid, kb)
    except Exception as exc:
        logging.exception("gifs_callback error")
        await reply_error(call.message, exc)
