"""➕ Someone else played — people who came along without voting, added to an
ended game before (or after) it is settled (services/players).

Drawn in the /dues message like every other dues screen (dues_hub view
"played", arg (game, page, from)). `from` is where Back leads: "p" the penalty
screen, "c" the settle card, "g" a game already settled.

  played_l:{rc}:{page}:{from}        — the list
  played_a:{rc}:{key}:{page}:{from}  — they played (key = penalty_panel._pick_key)
  played_x:{rc}:{key}:{page}:{from}  — take them off again
  played_n:{rc}:{page}:{from}        — someone new: reply with the name
"""
import logging
from datetime import datetime

from telebot.types import InlineKeyboardMarkup

import db
import money as _money
from bot_state import (bot, reply_error, _esc_md, is_chat_admin, _prune_pending, _pending_live,
                       _USER_FACING_EXCEPTIONS)
from handlers import dues_hub as _hub
from handlers.penalty_panel import _pick_key
from rollcall_manager import manager
from services import dues as dues_svc
from services import players as players_svc

_PAGE = 40
# (chat, admin) → {"rc", "page", "back", "mid", "_ts"}: a name is awaited.
_pending_player_input: dict = {}


def _people(cid: int, rc: int, back: str) -> list:
    return dues_svc.adhoc_addable(cid, rc) if back == "g" else dues_svc.penalty_addable(cid, rc)


def _added(rc: int) -> dict:
    """{button key: (book key, name)} of who can be taken off again."""
    return {_pick_key({"user_id": int(k[1:]) if k[0] == "u" else None, "member_name": name}): (k, name)
            for k, name in players_svc.added(rc).items()}


def view(cid: int, arg):
    rc, page, back = arg
    row, closure = db.get_rollcall_in_chat(rc, cid), db.get_game_closure(rc)
    if row is None or (back == "g") != (closure is not None):
        return _hub._card(cid, rc)          # settled or reversed meanwhile
    title = _esc_md(dues_svc.game_name(cid, row.get("title"), rc))
    people = _people(cid, rc, back)
    pages = max(1, -(-len(people) // _PAGE))
    page = max(0, min(page, pages - 1))
    n = len(db.get_rollcall_in_users(rc))
    lines = [f"➕ *Who else played {title}?*"]
    if back == "g":
        lines += [f"Tap a name: they are charged {_money.fmt(cid, closure['per_head'])}, like everyone else.",
                  "_The others keep their share. To split it again: reverse the game, then settle it._"]
    else:
        lines += ["Tap a name: they count as a player and share the ground cost.", f"👥 {n} player{_hub._s(n)} now"]
    kb = InlineKeyboardMarkup(row_width=2)
    if back != "g":
        for key, (_k, name) in _added(rc).items():
            kb.row(_hub._btn(f"✅ {name[:40]} · tap to take off", f"played_x:{rc}:{key}:{page}:{back}"))
    here = people[page * _PAGE:(page + 1) * _PAGE]
    _hub._name_rows(kb, [_hub._btn(p["label"][:32], f"played_a:{rc}:{_pick_key(p)}:{page}:{back}") for p in here],
                    [p["label"] for p in here])
    nav = ([_hub._btn("⬅", f"played_l:{rc}:{page - 1}:{back}")] if page else []) + \
          ([_hub._btn("➡", f"played_l:{rc}:{page + 1}:{back}")] if page < pages - 1 else [])
    if nav:
        kb.row(*nav)
    kb.row(_hub._btn("✏️ Someone new", f"played_n:{rc}:{page}:{back}"),
           _hub._btn("◀ Done", {"p": f"settle_pen:{rc}", "g": f"dueshub:game:{rc}"}.get(back, f"setcol_b:{rc}")))
    return "\n".join(lines), kb


_hub._VIEWS["played"] = view


async def _add(cid: int, rc: int, back: str, user, **who) -> str:
    """Add one person; the sentence that says so."""
    name = user.first_name or user.username or "Admin"
    if back == "g":
        async with manager.get_chat_write_lock(cid):
            known = who.get("user_id") if who.get("user_id") is not None else who.get("guest")
            done = dues_svc.add_adhoc(cid, who.get("guest") or str(who.get("user_id") or ""), user.id, name,
                                      rollcall_id=rc, known_identity=known, new_name=who.get("new_name"))
        from handlers.dues import _post_saved
        await _post_saved(cid, done["announcement"])
        return f"✅ {done.get('label') or done['member_name']} is charged {_money.fmt(cid, done['per_head'])}"
    async with manager.get_chat_write_lock(cid):
        done = players_svc.add(cid, rc, user.id, name, **who)
    return f"✅ {done['name']} played — {done['in_count']} players now"


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("played_"))
async def played_callback(call):
    try:
        cid, mid = call.message.chat.id, call.message.message_id
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(call.id, "⛔ Admins only", show_alert=True)
            return
        kind, rc, *rest = call.data.split(":")
        rc, back = int(rc), rest[-1]
        page = int(rest[-2])
        if db.get_rollcall_in_chat(rc, cid) is None or back not in ("p", "c", "g"):
            await bot.answer_callback_query(call.id, "That game isn't in this group.", show_alert=True)
            return
        if not db.get_or_create_chat(cid).get("dues_enabled"):
            await bot.answer_callback_query(call.id, "Dues is off for this group.", show_alert=True)
            return
        said, alert = None, False
        try:
            if kind == "played_a":
                who = next((p for p in _people(cid, rc, back) if _pick_key(p) == rest[0]), None)
                if who is None:
                    said = "Already on the list."
                else:
                    said = await _add(cid, rc, back, call.from_user, user_id=who["user_id"],
                                      guest=None if who["user_id"] is not None else who["member_name"])
            elif kind == "played_x":
                hit = _added(rc).get(rest[0])
                if hit is None:
                    said = "Already taken off."
                else:
                    async with manager.get_chat_write_lock(cid):
                        done = players_svc.remove(cid, rc, hit[0], call.from_user.id,
                                                  call.from_user.first_name or call.from_user.username or "Admin")
                    said = f"↩️ {done['name']} taken off — {done['in_count']} players now"
            elif kind == "played_n":
                await bot.answer_callback_query(call.id)
                await _hub.ask(cid, mid, "✏️ *Who else played?*\n\nReply to this message with their name, "
                                         "like `Raju`.\nA member of this group: their `@username`.",
                               f"played_l:{rc}:{page}:{back}")
                _prune_pending(_pending_player_input)
                _pending_player_input[(cid, call.from_user.id)] = {
                    "rc": rc, "page": page, "back": back, "mid": mid, "_ts": datetime.now().timestamp()}
                return
        except _USER_FACING_EXCEPTIONS as exc:      # refused: say why where they tapped
            said, alert = str(exc), True
        await bot.answer_callback_query(call.id, said and said[:200], show_alert=alert)
        await _hub.show(cid, mid, "played", (rc, page, back))
    except Exception as exc:
        logging.exception("played_callback error")
        await reply_error(call.message, exc)


def _is_player_reply(m) -> bool:
    """A name is any text, so only a real reply to the question counts: the
    admin's next ordinary message must never become a player."""
    if m.from_user is None or not isinstance(m.text, str) or m.text.startswith("/"):
        return False
    key = (m.chat.id, m.from_user.id)
    return (_pending_live(_pending_player_input, key)
            and getattr(m.reply_to_message, "message_id", None) == _pending_player_input[key]["mid"])


@bot.message_handler(func=_is_player_reply)
async def player_name_reply(message):
    try:
        cid, uid = message.chat.id, message.from_user.id
        asked = _pending_player_input.get((cid, uid))
        if asked is None or not await is_chat_admin(cid, uid):
            return
        # A name the bot refuses is answered, and the question stays open.
        await _add(cid, asked["rc"], asked["back"], message.from_user, new_name=message.text)
        _pending_player_input.pop((cid, uid), None)
        await _hub.show(cid, asked["mid"], "played", (asked["rc"], asked["page"], asked["back"]))
    except Exception as exc:
        await reply_error(message, exc)
