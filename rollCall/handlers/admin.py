"""
Admin handlers: /delete_user, /set_status, /audit_log, /gentoken, /api_usage, audit_pagination_callback
"""
import html
import logging
from datetime import datetime, timedelta, timezone

from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

from bot_state import (
    bot, _pending_deletes, _pending_overrides, _esc_md, _prune_pending, reply_error,
    guarded, is_chat_admin, safe_edit_text, send_long,
)
from db import generate_api_token, insert_api_token, revoke_api_token, _hash_token
from exceptions import (
    rollCallNotStarted, insufficientPermissions, parameterMissing, incorrectParameter,
)
from functions import admin_rights, roll_call_not_started
from models import User
from rollcall_manager import manager
from services.common import ensure_rc_number, rc_db_id
from services import admin as admin_svc
from utils.text import parse_rc_suffix


_AUDIT_PER_PAGE = 15

_AUDIT_LABELS = {
    "new_rollcall":          "📋 New Rollcall",
    "end_rollcall":          "🏁 End Rollcall",
    "set_admins":            "🔧 Admin Mode ON",
    "unset_admins":          "🔧 Admin Mode OFF",
    "delete_template":       "🗑️ Delete Template",
    "create_template":       "📝 Create/Update Template",
    "schedule_template":     "📅 Schedule Template",
    "start_template":        "▶️ Start Template",
    "sif":                   "➡️ Set IN For",
    "sof":                   "➡️ Set OUT For",
    "smf":                   "➡️ Set MAYBE For",
    "delete_user":           "🗑️ Delete User",
    "set_status":            "🔄 Set Status",
    "rename_user":           "✏️ Rename",
    "split_guest":           "✂️ Split guest",
    "toggle_ghost_tracking": "👻 Ghost Tracking",
    "buzz":                  "📢 Buzz",
    "shh_on":                "🤫 Quiet Mode ON",
    "shh_off":               "🔊 Quiet Mode OFF",
    "timezone":              "🕐 Timezone",
}


def _ts() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _fmt_audit_entry(r: dict, max_len: int = 0) -> str:
    """One line; with max_len, what was done to whom is cut to fit it."""
    ts = str(r.get("created_at", ""))[:16].replace("T", " ")
    admin = r.get("admin_name") or "—"
    label = _AUDIT_LABELS.get(r.get("action_type", ""), r.get("action_type", ""))
    suffix = "  ·  ".join(str(v) for v in (r.get("target_name"), r.get("details")) if v)
    if max_len:
        admin = admin if len(admin) <= 20 else admin[:19] + "…"
        room = max(0, max_len - len(f"• {ts}  {admin}  {label}  "))
        if len(suffix) > room:
            suffix = suffix[:room - 1] + "…" if room > 1 else ""
    return (f"• <code>{html.escape(ts)}</code>  <b>{html.escape(admin)}</b>  {html.escape(label)}"
            + (f"  {html.escape(suffix)}" if suffix else ""))


def _audit_lines(records: list) -> list:
    """The page's entries, shortened only when they'd outgrow Telegram's
    4096-character message (/audit_log 50 used to be refused outright)."""
    from utils.text import TG_TEXT_LIMIT
    lines = [_fmt_audit_entry(r) for r in records]
    room = TG_TEXT_LIMIT - 200              # header, page numbers
    if sum(len(ln) + 1 for ln in lines) > room:
        lines = [_fmt_audit_entry(r, max_len=room // len(records) - 30) for r in records]  # 30: tags
    return lines


def _build_audit_keyboard(page: int, total_pages: int, per_page: int) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=3)
    prev = InlineKeyboardButton("← Prev", callback_data=f"audit_pg_{page-1}_{per_page}") \
        if page > 1 else InlineKeyboardButton("·", callback_data="audit_noop")
    label = InlineKeyboardButton(f"{page}/{total_pages}", callback_data="audit_noop")
    nxt = InlineKeyboardButton("Next →", callback_data=f"audit_pg_{page+1}_{per_page}") \
        if page < total_pages else InlineKeyboardButton("·", callback_data="audit_noop")
    markup.add(prev, label, nxt)
    return markup


async def _send_audit_page(cid: int, page: int, per_page: int, edit_msg_id: int = None):
    data = admin_svc.get_audit_log(cid, page=page, per_page=per_page)
    total = data["total"]
    if total == 0:
        text = "No commands recorded yet."
        if edit_msg_id:
            await bot.edit_message_text(text, cid, edit_msg_id)
        else:
            await bot.send_message(cid, text)
        return

    page = data["page"]
    total_pages = data["total_pages"]
    records = data["records"]

    lines = [f"<b>🔍 Audit Log — Page {page}/{total_pages}  ({total} total)</b>", ""]
    lines += _audit_lines(records)
    text = "\n".join(lines)
    markup = _build_audit_keyboard(page, total_pages, per_page) if total_pages > 1 else None

    if edit_msg_id:
        try:
            await bot.edit_message_text(text, cid, edit_msg_id, parse_mode="HTML", reply_markup=markup)
        except Exception as e:
            if "message is not modified" not in str(e):
                raise
    else:
        await bot.send_message(cid, text, parse_mode="HTML", reply_markup=markup)


async def _close_question(pending: dict, cid: int, admin_id: int) -> None:
    """An admin has one open question of a kind. Asking again closes the one
    before: its button would have answered the NEW question (someone else
    removed)."""
    old = pending.pop((cid, admin_id), None)
    if old and old.get("msg_id"):
        await safe_edit_text(cid, old["msg_id"], "Replaced by a newer question below.")


@bot.message_handler(func=lambda message: (message.text.split(" "))[0].split("@")[0].lower() == "/delete_user")
async def delete_user(message):
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")
        elif len(message.text.split(" ")) <= 1:
            raise parameterMissing("Add the person's name after the command — e.g. /delete_user Raju.")
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")

        msg = message.text
        cid = message.chat.id
        arr = msg.split(" ")
        had_suffix = len(arr) > 1 and "::" in arr[-1]
        rc_number, arr = parse_rc_suffix(arr)
        if had_suffix:
            ensure_rc_number(cid, rc_number, manager)

        name = " ".join(arr[1:])
        if not name.strip():
            raise parameterMissing("Add the person's name after the command — e.g. /delete_user Raju.")
        admin_id = message.from_user.id

        _prune_pending(_pending_deletes)
        _prune_pending(_pending_overrides)
        # Stash the rollcall's db id, not just its position: the confirm tap
        # resolves by id, so an earlier rollcall closing in the meantime
        # can't redirect the delete onto a different one.
        target_rc = manager.get_rollcall(cid, rc_number)
        await _close_question(_pending_deletes, cid, admin_id)
        asked = _pending_deletes[(cid, admin_id)] = {
            'name': name,
            'rc_number': rc_number,
            'rc_db_id': rc_db_id(target_rc) if target_rc is not None else None,
            '_ts': datetime.now().timestamp(),
        }
        markup = InlineKeyboardMarkup(row_width=2)
        markup.add(
            InlineKeyboardButton("✅ Yes, delete", callback_data=f"delconf_yes_{rc_number}_{admin_id}"),
            InlineKeyboardButton("❌ Cancel",      callback_data=f"delconf_no_{rc_number}_{admin_id}"),
        )
        sent = await bot.send_message(
            cid,
            f"⚠️ Remove *{_esc_md(name)}* from rollcall #{rc_number + 1}?",
            parse_mode="Markdown",
            reply_markup=markup,
        )
        asked["msg_id"] = getattr(sent, "message_id", None)

    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/audit_log")
async def audit_log_command(message):
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")
        cid = message.chat.id
        parts = message.text.strip().split()
        per_page = _AUDIT_PER_PAGE
        if len(parts) > 1:
            try:
                per_page = max(5, min(50, int(parts[1])))
            except ValueError:
                pass
        await _send_audit_page(cid, page=1, per_page=per_page)
    except (insufficientPermissions,) as e:
        await reply_error(message, e)
    except Exception:
        logging.exception("Error in /audit_log")
        await bot.send_message(message.chat.id, "Error fetching audit log.")


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/api_usage")
async def api_usage_command(message):
    """The Integrations usage dashboard in Telegram (services/api_usage) —
    the same numbers, for admins who run the group from the chat."""
    try:
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")
        parts = message.text.strip().split()
        days = 7
        if len(parts) > 1:
            try:
                days = int(parts[1].rstrip("d"))
            except ValueError:
                raise incorrectParameter("Usage: /api_usage [days] — 1, 7, 30 or 90 (default 7)")
        from services import api_usage
        await send_long(message.chat.id, api_usage.summary_text(message.chat.id, days))
    except (insufficientPermissions, incorrectParameter) as e:
        await reply_error(message, e)
    except Exception as e:
        await reply_error(message, e)


_RENAME_HELP = ("Who, and what name? Reply to their message with /rename New Name, or type "
                "/rename @username New Name, or /rename Old Name = New Name.")


def _parse_rename(message) -> tuple[dict, str]:
    """(who, new name) from a /rename command. who: {"user_id"} or {"guest"}."""
    from services import rename as rename_svc
    cid = message.chat.id
    rest = message.text.partition(" ")[2].strip()
    # A member without a username, picked from Telegram's @ list.
    for e in getattr(message, "entities", None) or []:
        if e.type == "text_mention" and e.user:
            raw = message.text.encode("utf-16-le")   # Telegram counts in UTF-16
            return {"user_id": e.user.id}, raw[(e.offset + e.length) * 2:].decode("utf-16-le").strip(" =")
    if "=" in rest:
        old, _, new = rest.partition("=")
        return rename_svc.find(cid, old.strip(' "“”')), new.strip(' "“”')
    if rest.startswith("@"):
        who, _, new = rest.partition(" ")
        return rename_svc.find(cid, who), new.strip()
    replied = getattr(message, "reply_to_message", None)
    # In a forum topic every message "replies" to the topic's first one.
    if (replied is not None and getattr(replied, "content_type", "") != "forum_topic_created"
            and replied.from_user and not replied.from_user.is_bot):
        return {"user_id": replied.from_user.id}, rest
    parts = rest.split()
    if len(parts) == 2:
        return rename_svc.find(cid, parts[0]), parts[1]
    raise parameterMissing(_RENAME_HELP)


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/rename")
@guarded
async def rename_user(message):
    if message.chat.id > 0:
        raise incorrectParameter("Use /rename in the group.")
    if await admin_rights(message, manager) is False:
        raise insufficientPermissions("Only an admin can do that.")
    from services import rename as rename_svc
    who, new = _parse_rename(message)
    if not new:
        raise parameterMissing(_RENAME_HELP)
    off = "user_id" in who and new.lower() in ("off", "reset")
    done = await rename_svc.rename(message.chat.id, None if off else new, **who,
                                   admin_user_id=message.from_user.id,
                                   admin_name=message.from_user.first_name or "Admin")
    if not done["changed"]:
        await bot.send_message(message.chat.id, f"ℹ️ Already called {done['new']}.")
        return
    text = f"✏️ {done['old']} is now shown as {done['new']} in this group."
    if done.get("only_game"):
        text = f"✏️ {done['old']} on '{done['only_game']}' is now {done['new']} (that game only)."
    if done["past_games"]:
        text += (f"\nEarlier games of {done['old']} count for {done['new']} too ({done['past_games']}). "
                 f"Two different people? /split {done['new']}")
    await bot.send_message(message.chat.id, text)


_SPLIT_HELP = "/split Name — lists their games.\n/split Name = Other name : 12, 15 — those games were Other name's."


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/split")
@guarded
async def split_guest(message):
    """One guest name that was two people: list their games, then move some."""
    if message.chat.id > 0:
        raise incorrectParameter("Use /split in the group.")
    if await admin_rights(message, manager) is False:
        raise insufficientPermissions("Only an admin can do that.")
    from services import rename as rename_svc
    cid = message.chat.id
    rest = message.text.partition(" ")[2].strip()
    if not rest:
        raise parameterMissing(_SPLIT_HELP)
    who, eq, right = rest.partition("=")
    if not eq:
        r = rename_svc.games(cid, who.strip())
        lines = [f"✂️ {r['guest']} — games on record:"]
        lines += [f"{g['rollcall_id']} · {g['day']} · {g['title']}{' (open)' if g['open'] else ''}" for g in r["games"]]
        lines += ["", "If some were another person's, send their numbers:",
                  f"/split {r['guest']} = Other name : {r['games'][0]['rollcall_id'] if r['games'] else 12}"]
        await send_long(cid, "\n".join(lines))
        return
    other, _, nums = right.rpartition(":")
    ids = nums.replace(",", " ").split()
    if not other.strip() or not ids or not all(n.isascii() and n.isdigit() and len(n) < 16 for n in ids):
        raise parameterMissing(_SPLIT_HELP)
    done = await rename_svc.split(cid, who.strip(), other.strip(), ids, admin_user_id=message.from_user.id,
                                  admin_name=message.from_user.first_name or "Admin")
    n = done["moved"]
    await bot.send_message(cid, f"✂️ {n} game{'s' if n != 1 else ''} now {'count' if n != 1 else 'counts'} for "
                                f"{done['other']}; the rest stay with {done['guest']}.")


@bot.message_handler(func=lambda message: message.text.split("@")[0].split(" ")[0].lower() == "/set_status")
async def set_status_override(message):
    cid = message.chat.id
    try:
        if roll_call_not_started(message, manager) is False:
            raise rollCallNotStarted("No rollcall is open right now — an admin can start one with /src.")
        if await admin_rights(message, manager) is False:
            raise insufficientPermissions("Only an admin can do that.")

        parts = message.text.strip().split()
        rc_number, parts = parse_rc_suffix(parts)

        if len(parts) < 3:
            await bot.send_message(
                cid,
                "Usage: /set_status <name> <in|out|maybe> [::N]\n"
                "Example: /set_status Alice in"
            )
            return

        new_status = parts[-1].lower()
        if new_status not in ("in", "out", "maybe"):
            await bot.send_message(cid, "Status must be one of: in, out, maybe")
            return

        name = " ".join(parts[1:-1])

        ensure_rc_number(cid, rc_number, manager)

        rc = manager.get_rollcall(cid, rc_number)

        candidates = []
        bucket_map = (
            (rc.inList, 'in'), (rc.outList, 'out'), (rc.maybeList, 'maybe'), (rc.waitList, 'waitlist'),
        )
        wanted = name.lstrip("@").lower()
        for lst, status_name in bucket_map:
            for u in lst:
                if (u.username and u.username.lower() == wanted) or u.name.lower() == name.lower():
                    candidates.append((u, status_name))

        if not candidates:
            await bot.send_message(cid, f"⚠️ User '{name}' not found in rollcall #{rc_number + 1}.")
            return
        if len(candidates) > 1:
            distinct = {(u.user_id, s) for u, s in candidates}
            if len(distinct) > 1:
                hint = ", ".join(sorted({u.name for u, _ in candidates}))
                await bot.send_message(
                    cid,
                    f"⚠️ '{name}' matches multiple users ({hint}). Use the exact @username to disambiguate.",
                )
                return
        found_user, current_status = candidates[0]

        if current_status == new_status:
            await bot.send_message(
                cid,
                f"ℹ️ *{_esc_md(found_user.name)}* is already {new_status.upper()} in rollcall #{rc_number + 1}.",
                parse_mode="Markdown",
            )
            return

        admin_id = message.from_user.id
        await _close_question(_pending_overrides, cid, admin_id)
        asked = _pending_overrides[(cid, admin_id)] = {
            'user': found_user,
            'new_status': new_status,
            'rc_number': rc_number,
            'rc_db_id': rc_db_id(rc),
            '_ts': datetime.now().timestamp(),
        }

        markup = InlineKeyboardMarkup(row_width=2)
        markup.add(
            InlineKeyboardButton(f"✅ Move to {new_status.upper()}", callback_data=f"ovrd_yes_{rc_number}_{admin_id}"),
            InlineKeyboardButton("❌ Cancel",                         callback_data=f"ovrd_no_{rc_number}_{admin_id}"),
        )
        sent = await bot.send_message(
            cid,
            f"Move *{_esc_md(found_user.name)}* → *{new_status.upper()}* in rollcall #{rc_number + 1}?",
            parse_mode="Markdown",
            reply_markup=markup,
        )
        asked["msg_id"] = getattr(sent, "message_id", None)

    except (rollCallNotStarted, incorrectParameter, insufficientPermissions, parameterMissing) as e:
        await reply_error(cid, e)
    except Exception:
        logging.exception("Error in /set_status")
        await bot.send_message(cid, "Error processing /set_status, please try again.")


@bot.message_handler(commands=["gentoken"])
@guarded
async def gentoken_command(message):
    cid = message.chat.id
    uid = message.from_user.id

    if message.chat.type not in ("group", "supergroup"):
        await bot.send_message(cid, "⛔ /gentoken only works in group chats.")
        return

    # Always require Telegram admin status — independent of the bot's admin_rights setting.
    try:
        member = await bot.get_chat_member(cid, uid)
    except Exception:
        logging.exception("gentoken: get_chat_member failed")
        await bot.send_message(cid, "⚠️ Could not verify your admin status. Please try again.")
        return

    if member.status not in ("administrator", "creator"):
        await bot.send_message(cid, "⛔ Only Telegram group admins can generate API tokens.")
        return

    token = generate_api_token()
    expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=365)
    requester_name = message.from_user.first_name or message.from_user.username or str(uid)
    chat_title = message.chat.title or str(cid)

    insert_api_token(
        token_hash=_hash_token(token),
        chat_id=cid,
        scopes="admin,read,vote",
        label=f"{chat_title} — /gentoken by {requester_name}",
        issued_by_user_id=uid,
        expires_at=expires_at,
    )

    # Build the DM in HTML, not Markdown: the token is `rc_<hex>` and contains
    # an underscore, which legacy Markdown reads as an unterminated italic
    # when the token appears in plain text — producing "can't parse
    # entities". HTML escapes cleanly.
    #
    # The standalone admin console (and its one-click #token= login link)
    # was retired 2026-08-10 — every day-to-day task moved to the group web
    # page (see /weblink) back in 2026-08-05. This token is now purely for
    # scripted/API access.
    dm_text = (
        f"🔑 <b>API Token — {html.escape(chat_title)}</b>\n\n"
        f"<code>{html.escape(token)}</code>\n\n"
        f"⚠️ <i>Save this now — it won't be shown again.</i>\n\n"
        f"<b>Chat ID:</b> <code>{cid}</code>\n"
        f"<b>Scopes:</b> read, vote, admin\n"
        f"<b>Expires:</b> {expires_at.strftime('%d %b %Y')}\n\n"
        f"💡 <i>For everyday admin tasks, your group's web page (/weblink) now does it all — no token needed, just sign in with Telegram. This token is for scripted/API access.</i>\n\n"
        f"When it expires, run /gentoken in the group again."
    )

    delivered = False
    try:
        await bot.send_message(uid, dm_text, parse_mode="HTML")
        delivered = True
        await bot.send_message(
            cid,
            f"✅ Token sent to you via DM, {requester_name}.\n"
            f"Expires: {expires_at.strftime('%d %b %Y')}.",
        )
    except Exception as e:
        if delivered:
            raise                   # only the group's "sent" note failed
        # Nobody received it: don't leave a year-long key behind.
        revoke_api_token(_hash_token(token))
        err = str(e).lower()
        if "forbidden" in err or "initiate conversation" in err or "bot was blocked" in err:
            try:
                me = await bot.get_me()
                start_link = f"\n\n👉 t.me/{me.username}"
            except Exception:
                start_link = ""
            await bot.send_message(
                cid,
                f"⚠️ {requester_name}, I couldn't DM you — please start a private chat with me "
                f"first, then run /gentoken again in this group.{start_link}",
            )
        else:
            logging.exception("gentoken: failed to send DM")
            await bot.send_message(cid, "⚠️ I couldn't send the token via DM, so I cancelled it. Please try again.")


@bot.callback_query_handler(func=lambda call: call.data and (
    call.data.startswith("audit_pg_") or call.data == "audit_noop"
))
async def audit_pagination_callback(call):
    try:
        if call.data == "audit_noop":
            await bot.answer_callback_query(call.id)
            return
        parts = call.data.split("_")  # audit_pg_<page>_<per_page>
        cid = call.message.chat.id
        # /audit_log is admin-only, but the page buttons it posts sit in the
        # group for anyone to tap — same gate, or a member could page through
        # the log an admin opened.
        if not await is_chat_admin(cid, call.from_user.id):
            await bot.answer_callback_query(
                call.id, "⛔ Only admins can view the audit log", show_alert=True)
            return
        # Same bounds /audit_log applies to what is typed: the numbers are
        # read back from the button, and nothing guarantees they are ours.
        page = max(1, int(parts[2]))
        per_page = max(5, min(50, int(parts[3])))
        await bot.answer_callback_query(call.id)
        await _send_audit_page(cid, page=page, per_page=per_page, edit_msg_id=call.message.message_id)
    except Exception as e:
        err_str = str(e)
        if "query is too old" in err_str or "query ID is invalid" in err_str:
            logging.warning(f"[{_ts()}] Stale audit callback ignored")
            return
        logging.exception("Error in audit_pagination_callback")
        try:
            await bot.answer_callback_query(call.id, "Error loading page")
        except Exception:
            pass  # already logged above; nothing more useful to do if even the alert fails
