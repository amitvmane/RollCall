"""
Teams on Telegram: the panel's ⚽ Teams button swaps the panel for the
team sheet, the way 📋 Lists does, and 🔙 Back returns to the panel.
/teams [::N] posts the same sheet as a message of its own.
/teams on|off (admin) — teams are opt-in per group and off by default.

Callback data: tm:<op>:<rollcall db id>[:<arg>]
  form:<n>  make n teams          shuf      reshuffle
  sw:<team>          swap picker: pick a player from <team>
  sp:<tok>[:<team>]  ...then who to swap them with (from <team>)
  sx:<tok>:<tok>[:<team>]  swap those two (<team>: where the second one was shown)
  mt:<tok>:<team>    just move one
  mv:<tok>  move a player on (sheets posted before the picker existed)
  lock / unlock / pub / pubpic (admin)   back   return to the panel
  view      redraw

With a sport set and 2–4 teams, the sheet is the lineup (services/lineup):
positions are arranged on the web page (🏟 button); publish posts the
text (pub) or a picture of the pitch (pubpic).

The sheet itself carries at most six buttons; the picker shows one team's
names at a time, three to a row, so an 8v8 stays readable.

All rules live in services.teams (shared with the web page). Changes are
made under the chat write lock; anything sent to Telegram happens after it.

Live sheets: every message showing a sheet (the panel switched to Teams,
/teams, /lineup text or picture) is remembered and EDITED in place when the
teams change anywhere — the web page, another sheet's buttons, a vote. An
edit sends no notification, so arranging on the web pings nobody. Published
posts are a record of what was announced and are never edited.
"""
import logging
from types import SimpleNamespace

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto

import chat_outbox
from bot_state import bot, best_effort, reply_error, safe_edit_text, send_long
from exceptions import incorrectParameter, insufficientPermissions, rollCallNotStarted
from functions import admin_rights
from rollcall_manager import manager
from services import lineup as lineup_svc
from services import teams as teams_svc
from services.common import find_rollcall_index
from utils.tasks import spawn
from utils.text import parse_rc_suffix, split_for_telegram

_NAME_LABEL = 14
_PER_ROW = 3
# Telegram refuses a keyboard of more than 100 buttons — the picker would
# fail to draw. Past this many players on one team, swaps are made on the web.
_MAX_MOVE_BUTTONS = 80


def _move_buttons_fit(v: dict) -> bool:
    return max((len(t["players"]) for t in v["teams"]), default=0) <= _MAX_MOVE_BUTTONS


def _rows(markup: InlineKeyboardMarkup, buttons: list) -> None:
    for i in range(0, len(buttons), _PER_ROW):
        markup.row(*buttons[i:i + _PER_ROW])


def _team(v: dict, no) -> dict:
    return next((t for t in v["teams"] if str(t["no"]) == str(no)), v["teams"][0])


def _team_of(v: dict, key: str) -> dict:
    return next(t for t in v["teams"] if any(p["key"] == key for p in t["players"]))


def _cb(op: str, rc_id: int, arg: str = "") -> str:
    return f"tm:{op}:{rc_id}" + (f":{arg}" if arg else "")


def _publish_buttons(rc_id: int, lv) -> list:
    if lv and lv.get("available"):
        return [InlineKeyboardButton("📣 Post text", callback_data=_cb("pub", rc_id)),
                InlineKeyboardButton("🖼 Post picture", callback_data=_cb("pubpic", rc_id))]
    return [InlineKeyboardButton("📣 Publish", callback_data=_cb("pub", rc_id))]


def teams_keyboard(rc_id: int, v: dict, lv: dict | None = None, web_url: str = "") -> InlineKeyboardMarkup:
    """lv: the lineup view (services.lineup) when the group plays a sport;
    web_url: the group's page, for the 🏟 Arrange button."""
    markup = InlineKeyboardMarkup(row_width=2)
    if not v["formed"]:
        markup.add(*[InlineKeyboardButton(f"⚽ {n} teams", callback_data=_cb("form", rc_id, str(n)))
                     for n in range(teams_svc.MIN_TEAMS, teams_svc.MAX_TEAMS + 1)])
    elif not v["locked"]:
        shuffle = InlineKeyboardButton("🔀 Reshuffle", callback_data=_cb("shuf", rc_id))
        if _move_buttons_fit(v):
            markup.row(shuffle, InlineKeyboardButton("🔁 Swap players", callback_data=_cb("sw", rc_id, "1")))
        else:
            markup.row(shuffle)
        if lv and lv.get("available"):
            row = [InlineKeyboardButton("🔒 Lock", callback_data=_cb("lock", rc_id))]
            if web_url:
                row.append(InlineKeyboardButton("🏟 Arrange on web", url=web_url))
            markup.row(*row)
            markup.row(*_publish_buttons(rc_id, lv))
        else:
            markup.row(
                InlineKeyboardButton("🔒 Lock", callback_data=_cb("lock", rc_id)),
                InlineKeyboardButton("📣 Publish", callback_data=_cb("pub", rc_id)),
            )
            if web_url:
                markup.row(InlineKeyboardButton("🌐 Edit on web", url=web_url))
        nxt_count = v["count"] % teams_svc.MAX_TEAMS + 1
        if nxt_count < teams_svc.MIN_TEAMS:
            nxt_count = teams_svc.MIN_TEAMS
        last = [InlineKeyboardButton(f"🔢 {nxt_count} teams", callback_data=_cb("form", rc_id, str(nxt_count)))]
        if v.get("versions_saved"):
            last.append(InlineKeyboardButton(f"🕘 Versions ({v['versions_saved']})", callback_data=_cb("vers", rc_id)))
        last.append(InlineKeyboardButton("🔙 Back", callback_data=_cb("back", rc_id)))
        markup.row(*last)
        return markup
    else:
        markup.row(*_publish_buttons(rc_id, lv))
        locked_row = [InlineKeyboardButton("🔓 Unlock", callback_data=_cb("unlock", rc_id))]
        if v.get("versions_saved"):
            locked_row.append(InlineKeyboardButton(f"🕘 Versions ({v['versions_saved']})",
                                                   callback_data=_cb("vers", rc_id)))
        markup.row(*locked_row)
    markup.add(InlineKeyboardButton("🔙 Back", callback_data=_cb("back", rc_id)))
    return markup


def _sheet_text(rc, v: dict, lv: dict | None = None) -> str:
    if lv and lv.get("available"):
        text = lineup_svc.render_text(rc, lv)
        if not v["locked"]:
            text += ("\n\n🏟 Arrange positions and formations on the group's web page."
                     if lv.get("kind") == "pitch" else
                     "\n\n🏏 Give each player a role (WK, BAT, AR, BOWL) on the group's web page.")
        return text
    text = teams_svc.render_text(rc, v)
    if v["formed"] and not v["locked"]:
        text += ("\n\n🔁 Swap players trades two players, so the teams stay even." if _move_buttons_fit(v)
                 else "\n\nToo many players for buttons — move players on the group's web page (🌐 Vote on Web).")
    elif not v["formed"]:
        text += "\n\nPick how many teams — players are split at random."
    return text


def _name_buttons(players: list, data) -> list:
    """One button per player, data(p) as its callback. Two players whose
    labels read the same (namesakes, or names alike in their first 14
    letters) get a (2), (3)… in sheet order, so the picker can tell them
    apart; an empty name would make Telegram refuse the whole keyboard."""
    seen: dict = {}
    out = []
    for p in players:
        label = (p["name"] or "")[:_NAME_LABEL].strip() or "?"
        seen[label] = seen.get(label, 0) + 1
        if seen[label] > 1:
            label = f"{label} ({seen[label]})"
        out.append(InlineKeyboardButton(label, callback_data=data(p)))
    return out


def _cancel(rc_id: int) -> InlineKeyboardButton:
    return InlineKeyboardButton("✖ Cancel", callback_data=_cb("view", rc_id))


def _tab(t: dict, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(f"{t['emoji']} Team {t['label']} ▸", callback_data=data)


def pick_screen(rc, v: dict, team_no) -> tuple[str, InlineKeyboardMarkup]:
    """Swap, step 1: one team's names; tabs reach the other teams."""
    team = _team(v, team_no)
    markup = InlineKeyboardMarkup()
    _rows(markup, _name_buttons(team["players"],
                                lambda p: _cb("sp", rc.id, teams_svc.button_token(p["key"]))))
    _rows(markup, [_tab(t, _cb("sw", rc.id, str(t["no"]))) for t in v["teams"] if t["no"] != team["no"]]
          + [_cancel(rc.id)])
    return (teams_svc.render_text(rc, v)
            + f"\n\n🔁 Who swaps? Pick a player from {team['emoji']} Team {team['label']}."), markup


def partner_screen(rc, v: dict, key: str, team_no=None) -> tuple[str, InlineKeyboardMarkup]:
    """Swap, step 2: who to trade the picked player with — or just move them."""
    own = _team_of(v, key)
    others = [t for t in v["teams"] if t["no"] != own["no"]]
    target = next((t for t in others if str(t["no"]) == str(team_no)), None) or others[0]
    name = next(p["name"] for p in own["players"] if p["key"] == key)
    tok = teams_svc.button_token(key)
    markup = InlineKeyboardMarkup()
    # The partner's team rides along so a swap tapped after the teams
    # changed (a reshuffle, another swap) is caught, not applied backwards.
    _rows(markup, _name_buttons(target["players"], lambda p: _cb(
        "sx", rc.id, f"{tok}:{teams_svc.button_token(p['key'])}:{target['no']}")))
    _rows(markup, [_tab(t, _cb("sp", rc.id, f"{tok}:{t['no']}")) for t in others if t["no"] != target["no"]])
    markup.row(InlineKeyboardButton(f"➡ Just move {name[:_NAME_LABEL]} to {target['label']}",
                                    callback_data=_cb("mt", rc.id, f"{tok}:{target['no']}")),
               _cancel(rc.id))
    return (teams_svc.render_text(rc, v)
            + f"\n\n🔁 Swap {name} ({own['emoji']} Team {own['label']}) with… "
              f"a player from {target['emoji']} Team {target['label']}."), markup


def versions_screen(rc, v: dict) -> tuple[str, InlineKeyboardMarkup]:
    """Saved (published) versions, newest first, each with a Restore button;
    admins can clear them all. What restoring would change is spelled out."""
    saved = teams_svc.versions(rc, v)
    lines = [teams_svc.render_text(rc, v), "", "🕘 Published versions (newest first):"]
    markup = InlineKeyboardMarkup()
    for s in saved:
        if s["changes"]:
            shown = ", ".join(s["changes"][:4]) + (f" +{len(s['changes']) - 4} more" if len(s["changes"]) > 4 else "")
            what = f"restoring: {shown}"
        else:
            what = "same as now"
        lines.append(f"v{s['no']} · {s['by']} · {s['ago']} · {s['sizes']} — {what}")
    if v["locked"]:
        lines.append("🔒 Unlock the teams to restore a version.")
    else:
        _rows(markup, [InlineKeyboardButton(f"↩ Restore v{s['no']}", callback_data=_cb("rv", rc.id, str(s["no"])))
                       for s in saved if s["changes"]])
    if not saved:
        lines.append("None saved — each Publish saves one.")
    else:
        markup.row(InlineKeyboardButton("🗑 Clear versions (admin)", callback_data=_cb("vclr", rc.id)))
    recent = teams_svc.recent_changes(rc)
    if recent:
        extra = ["", "📝 Last changes:"] + [
            f"• {c['by']} {c['text']}" + (f" · {c['ago']}" if c["ago"] else "") for c in recent]
        # Never at the cost of the screen: Telegram refuses an edit over 4096
        # characters, and a big game's sheet can be long.
        if len("\n".join(lines + extra)) <= 4000:
            lines += extra
    markup.row(_cancel(rc.id))
    return "\n".join(lines), markup


async def show_teams(call, cid: int, rc) -> None:
    """The panel's ⚽ Teams button — show the sheet in place of the panel."""
    if not teams_svc.enabled(cid):
        await bot.answer_callback_query(call.id, teams_svc.OFF_MESSAGE, show_alert=True)
        return
    await bot.answer_callback_query(call.id)
    v = teams_svc.view(rc)
    lv = lineup_svc.view(rc, v)
    text, markup = _content("sheet", rc, v, lv, _web_url(cid, rc.id))
    if await safe_edit_text(cid, call.message.message_id, text, reply_markup=markup):
        track_sheet(cid, rc.id, call.message.message_id, "sheet", _sig(text, markup))


@bot.message_handler(func=lambda m: bool(m.text) and m.text.split()[0].split("@")[0].lower() == "/teams")
async def teams_cmd(message):
    """/teams [::N] — post the team sheet (with its buttons) for a rollcall.
    /teams on|off — an admin turns teams on or off for the group."""
    cid = message.chat.id
    try:
        args = message.text.split()[1:]
        if args and args[0].lower() in ("on", "off"):
            if not await admin_rights(message, manager):
                raise insufficientPermissions("Only an admin can turn teams on or off.")
            on = args[0].lower() == "on"
            teams_svc.set_enabled(cid, on, message.from_user.id,
                                  message.from_user.first_name or message.from_user.username or "Admin")
            await bot.send_message(cid, "⚽ Teams on — use /teams or the ⚽ Teams button on a rollcall."
                                   if on else "⚽ Teams off — the Teams button is hidden.")
            await _redraw_open_panels(cid)
            return
        if not teams_svc.enabled(cid):
            await bot.send_message(cid, teams_svc.OFF_MESSAGE)
            return
        idx, _rest = parse_rc_suffix(args)
        rollcalls = manager.get_rollcalls(cid)
        if not rollcalls:
            raise rollCallNotStarted("No rollcall is open — teams are made from an open game's IN list.")
        if idx >= len(rollcalls):
            raise incorrectParameter(f"There is no rollcall ::{idx + 1}.")
        rc = rollcalls[idx]
        v = teams_svc.view(rc)
        lv = lineup_svc.view(rc, v)
        text, markup = _content("sheet", rc, v, lv, _web_url(cid, rc.id))
        sent = await send_long(cid, text, reply_markup=markup)
        if sent is not None and len(split_for_telegram(text)) == 1:
            track_sheet(cid, rc.id, sent.message_id, "sheet", _sig(text, markup))
    except Exception as e:
        await reply_error(message, e)


async def _redraw_open_panels(cid: int) -> None:
    """Show or hide the ⚽ Teams button on panels already posted."""
    from handlers.lifecycle import _update_panel
    for idx, rc in enumerate(manager.get_rollcalls(cid)):
        await best_effort(_update_panel(cid, idx + 1, rc), "panel redraw", cid)


async def _is_admin(call) -> bool:
    return bool(await admin_rights(
        SimpleNamespace(chat=call.message.chat, from_user=call.from_user), manager))


def _player(v: dict, token: str) -> str:
    """The sheet key a button stands for — refused if they've left since."""
    key = teams_svc.player_by_token(v, token)
    if key is None:
        raise incorrectParameter("That player isn't IN any more.")
    return key


def _actor(call) -> str:
    u = call.from_user
    return u.first_name or u.username or str(u.id)


@bot.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith("tm:"))
async def teams_callback(call):
    cid = call.message.chat.id
    try:
        parts = call.data.split(":", 3)
        if len(parts) < 3:
            await bot.answer_callback_query(call.id, "Invalid action")
            return
        op, arg = parts[1], (parts[3] if len(parts) == 4 else "")
        try:
            rc_id = int(parts[2])
        except ValueError:
            await bot.answer_callback_query(call.id, "Invalid action")
            return

        # A rollcall id from the button is only trusted for an OPEN rollcall
        # of THIS chat (callback data can be forged).
        if find_rollcall_index(cid, rc_id, manager) is None:
            await bot.answer_callback_query(call.id, "That rollcall has ended.", show_alert=True)
            return

        if op == "back":
            await _back_to_panel(call, cid, rc_id)
            return
        if not teams_svc.enabled(cid):
            await bot.answer_callback_query(call.id, teams_svc.OFF_MESSAGE, show_alert=True)
            return

        is_admin = await _is_admin(call) if op in ("lock", "unlock", "pub", "pubpic", "vclr") else False
        actor, actor_id = _actor(call), call.from_user.id
        toast, post, screen = "", None, None
        async with manager.get_chat_write_lock(cid):
            idx = find_rollcall_index(cid, rc_id, manager)
            if idx is None:
                rc = None
            else:
                rc = manager.get_rollcall(cid, idx)
                toks = arg.split(":") + [""]
                if op in ("sw", "sp", "sx", "mt"):
                    teams_svc.check_editable(rc)
                    v = teams_svc.view(rc)
                    if op in ("sw", "sp") and not _move_buttons_fit(v):
                        # A picker posted before the team grew past the cap.
                        raise incorrectParameter("Too many players for buttons — swap players "
                                                 "on the group's web page (🌐 Vote on Web).")
                if op == "sw":
                    screen = ("pick", toks[0] or "1")
                elif op == "sp":
                    screen = ("partner", _player(v, toks[0]), toks[1])
                elif op == "sx":
                    a, b = _player(v, toks[0]), _player(v, toks[1])
                    if toks[2] and str(_team_of(v, b)["no"]) != toks[2]:
                        # Shown a stale partner list: draw the picker afresh.
                        toast = "The teams changed — pick again."
                        screen = ("pick", str(_team_of(v, a)["no"]))
                    else:
                        v = teams_svc.swap(rc, a, b, actor, actor_id=actor_id)
                        toast = "{} ⇄ {}".format(*v["swapped"])
                elif op == "mt":
                    v = teams_svc.move(rc, _player(v, toks[0]), toks[1] or None, actor, actor_id=actor_id)
                    toast = f"{v['moved']['name']} → Team {v['moved']['team']}"
                elif op == "form":
                    v = teams_svc.form(rc, arg, actor, actor_id=actor_id)
                    toast = f"{v['count']} teams made"
                elif op == "shuf":
                    v = teams_svc.reshuffle(rc, actor, actor_id=actor_id)
                    toast = "Reshuffled"
                elif op == "mv":
                    v = teams_svc.move(rc, _player(teams_svc.view(rc), arg), None, actor, actor_id=actor_id)
                    toast = f"{v['moved']['name']} → Team {v['moved']['team']}"
                elif op in ("lock", "unlock"):
                    v = teams_svc.set_locked(rc, op == "lock", is_admin, actor, actor_id=actor_id)
                    toast = "Teams locked" if op == "lock" else "Teams unlocked"
                elif op in ("pub", "pubpic"):
                    v, post = teams_svc.publish(rc, is_admin, actor, actor_id=actor_id)
                    toast = f"Published v{v['published']['no']}"
                elif op == "vers":
                    # Viewable (and clearable) while locked; restore() refuses then.
                    v = teams_svc.view(rc)
                    if not v["formed"]:
                        raise incorrectParameter("No teams yet — make teams first.")
                    screen = ("versions",)
                elif op == "rv":
                    v = teams_svc.restore(rc, arg, actor, actor_id=actor_id)
                    toast = f"Restored v{v['restored']}"
                elif op == "vclr":
                    n = teams_svc.clear_versions(rc, is_admin, actor, actor_id=actor_id)
                    v = teams_svc.view(rc)
                    toast = f"Cleared {n} saved version(s)" if n else "Nothing to clear"
                else:
                    v = teams_svc.view(rc)
        if rc is None:
            await bot.answer_callback_query(call.id, "That rollcall has ended.", show_alert=True)
            return

        if screen and screen[0] == "versions":
            text, markup = versions_screen(rc, v)
        elif screen and screen[0] == "pick":
            text, markup = pick_screen(rc, v, screen[1])
        elif screen:
            text, markup = partner_screen(rc, v, screen[1], screen[2])
        else:
            lv = lineup_svc.view(rc, v)
            text, markup = _sheet_text(rc, v, lv), teams_keyboard(rc_id, v, lv, _web_url(cid, rc_id))
        await best_effort(bot.answer_callback_query(call.id, toast or None), "teams tap", cid)
        edited = await safe_edit_text(cid, call.message.message_id, text, reply_markup=markup)
        if screen:
            # A swap picker mid-use is left alone; its next tap re-checks the teams.
            forget_message(cid, call.message.message_id)
        elif edited:
            track_sheet(cid, rc_id, call.message.message_id, "sheet", _sig(text, markup))
        await refresh_sheets(cid, rc_id)     # every other sheet of this game
        if post:
            await post_published(cid, rc, v, post, actor, as_picture=(op == "pubpic"))
    except (incorrectParameter, insufficientPermissions) as e:
        await best_effort(bot.answer_callback_query(call.id, str(e), show_alert=True), "teams refusal", cid)
    except Exception:
        logging.exception("teams callback failed (%s)", call.data)
        await best_effort(bot.answer_callback_query(call.id, "⚠️ Something went wrong."), "teams error", cid)


def _web_url(cid: int, rc_id) -> str:
    """This game's teams on the group's page."""
    from handlers.lifecycle import _group_web_url
    return _group_web_url(cid, rc_id, go="teams")


async def post_published(cid: int, rc, v: dict, teams_text: str, actor: str,
                         as_picture: bool = False, via: str = "") -> None:
    """Post a publish to the group — the lineup's text or picture when the
    group plays a sport, else the team sheet. Outside the chat lock."""
    content = lineup_svc.publish_content(rc, v, teams_text, as_picture)
    by = f"📣 Published by {actor}{via}"
    if content["photo"] is not None and await best_effort(
            bot.send_photo(cid, content["photo"], caption=lineup_svc.fit_caption(content["caption"], by)),
            "lineup picture", cid):
        return
    # No picture, or Telegram refused it: the teams still reach the group as text.
    await best_effort(send_long(cid, content["text"] + f"\n\n{by}"), "teams publish", cid)


@bot.message_handler(func=lambda m: bool(m.text) and m.text.split()[0].split("@")[0].lower() == "/sport")
async def sport_cmd(message):
    """/sport — what the group does; /sport event | game | football | hockey | futsal | basketball | cricket (admin)."""
    cid = message.chat.id
    try:
        args = message.text.split()[1:]
        if not args:
            cur = lineup_svc.activity(cid)
            await bot.send_message(cid, "This group: " + lineup_svc.activity_note(cur)
                                   + "\nAn admin can change it: /sport event · game · football · hockey · futsal · basketball · cricket")
            return
        if not await admin_rights(message, manager):
            raise insufficientPermissions("Only an admin can set what the group does.")
        actor = message.from_user.first_name or message.from_user.username or "Admin"
        async with manager.get_chat_write_lock(cid):
            res = lineup_svc.set_activity(cid, args[0], message.from_user.id, actor)
            if lineup_svc.ACTIVITIES[res["activity"]]["sport"]:
                lineup_svc.autofill_open(cid, actor)
        await bot.send_message(cid, lineup_svc.activity_note(res["activity"]))
        if res["teams_changed"]:
            await _redraw_open_panels(cid)      # show or hide the ⚽ Teams button
        # A pitch, roles or plain lists now — in the background: paced edits
        # of every open game's sheets must not hold the command.
        spawn(refresh_all_sheets(cid))
    except Exception as e:
        await reply_error(message, e)


@bot.message_handler(func=lambda m: bool(m.text) and m.text.split()[0].split("@")[0].lower() == "/lineup")
async def lineup_cmd(message):
    """/lineup [pic] [::N] — post the lineup (text, or the pitch picture)."""
    cid = message.chat.id
    try:
        args = message.text.split()[1:]
        as_picture = any(a.lower() in ("pic", "picture", "photo") for a in args)
        args = [a for a in args if a.lower() not in ("pic", "picture", "photo")]
        if not teams_svc.enabled(cid):
            await bot.send_message(cid, teams_svc.OFF_MESSAGE)
            return
        if lineup_svc.sport(cid) is None:
            await bot.send_message(cid, "No sport set for this group — an admin can set one with "
                                        "/sport football, hockey, futsal or basketball (positions on a pitch or court) "
                                        "or /sport cricket (roles: WK, BAT, AR, BOWL).")
            return
        idx, _rest = parse_rc_suffix(args)
        rollcalls = manager.get_rollcalls(cid)
        if not rollcalls:
            raise rollCallNotStarted("No rollcall is open — the lineup is made from an open game's teams.")
        if idx >= len(rollcalls):
            raise incorrectParameter(f"There is no rollcall ::{idx + 1}.")
        rc = rollcalls[idx]
        v = teams_svc.view(rc)
        lv = lineup_svc.view(rc, v)
        if not lv["available"]:
            await bot.send_message(cid, "The lineup needs 2–4 teams — make them with /teams.")
            return
        kind = "pic" if as_picture else "text"
        text, markup = _content(kind, rc, v, lv, _web_url(cid, rc.id))
        if as_picture:   # showing it, not publishing it — no webhook, no publish stamp
            photo, caption = lineup_svc.picture(rc, lv)
            sent = await bot.send_photo(cid, photo, caption=lineup_svc.fit_caption(caption), reply_markup=markup)
        else:
            sent = await send_long(cid, text, reply_markup=markup)
            if len(split_for_telegram(text)) > 1:
                sent = None
        if sent is not None:
            track_sheet(cid, rc.id, sent.message_id, kind, _sig(text, markup))
    except Exception as e:
        await reply_error(message, e)


async def _back_to_panel(call, cid: int, rc_id: int) -> None:
    from handlers.lifecycle import _build_panel_text, get_status_keyboard
    await bot.answer_callback_query(call.id)
    forget_message(cid, call.message.message_id)
    idx = find_rollcall_index(cid, rc_id, manager)
    if idx is None:
        return
    rc = manager.get_rollcall(cid, idx)
    await safe_edit_text(cid, call.message.message_id, _build_panel_text(rc, idx + 1),
                         reply_markup=await get_status_keyboard(idx + 1, cid))


# ── Live sheets ─────────────────────────────────────────────────────────────
# (chat, rollcall db id) → {message id: {"kind", "sig"}}. kind: "sheet" (the
# sheet with its buttons), "text" (/lineup), "pic" (/lineup pic). sig is what
# the message shows now, so a redraw only edits a message whose content
# changed — a vote that doesn't move the teams costs no Telegram call.
# In memory: after a restart, older sheets catch up the next time they're used.
# At most this many followed per game: every change edits each of them, and
# a group's edits share Telegram's per-chat limit with its votes' panel
# redraws — a long arranging session on the web must not slow those down.
_SHEETS_PER_GAME = 3
# A /lineup pic is a re-uploaded picture, so it is redrawn once a burst of
# changes has settled, not on every drag.
PIC_SETTLE = 4.0
_live: dict[tuple[int, int], dict[int, dict]] = {}


def _content(kind: str, rc, v: dict, lv: dict, url: str):
    """(text, markup) a message of this kind shows for the teams as they are."""
    if kind == "sheet":
        return _sheet_text(rc, v, lv), teams_keyboard(rc.id, v, lv, url)
    markup = None
    if url and not lv.get("locked"):
        markup = InlineKeyboardMarkup()
        markup.add(InlineKeyboardButton("🏟 Arrange on web", url=url))
    return lineup_svc.render_text(rc, lv), markup


def _sig(text: str, markup) -> str:
    if markup is None:
        return text
    try:
        return text + "\x00" + markup.to_json()
    except Exception:
        return text + "\x00" + repr(getattr(markup, "keyboard", markup))


def track_sheet(cid: int, rc_id: int, msg_id, kind: str, sig: str) -> None:
    """Follow this message. Bookkeeping only — it must never fail the
    command that just sent the sheet."""
    try:
        forget_message(cid, msg_id)          # a message shows one game's sheet at a time
        entries = _live.setdefault((cid, rc_id), {})
        entries[msg_id] = {"kind": kind, "sig": sig}
        while len(entries) > _SHEETS_PER_GAME:   # the oldest scroll out of sight first
            panels = _panel_ids(cid)                # a panel's ⚽ Teams view is the last to go
            old_id = next((m for m in entries if m not in panels), next(iter(entries)))
            spawn(_retire(cid, old_id, entries.pop(old_id), _NOTE_OLDER))
    except Exception:
        logging.exception("could not follow teams sheet (chat=%s msg=%s)", cid, msg_id)


def forget_message(cid: int, msg_id) -> None:
    """The message no longer shows a sheet (the panel took it back)."""
    for key in [k for k in _live if k[0] == cid]:
        entries = _live[key]
        entries.pop(msg_id, None)
        if not entries:
            _live.pop(key, None)


def forget_rollcall(cid: int, rc_id) -> None:
    _live.pop((cid, rc_id), None)


_NOTE_OLDER = "(An older copy — it no longer updates. The newest one below does.)"
_NOTE_OFF = "(Teams are off — this no longer updates.)"


def _panel_ids(cid: int) -> set:
    """Message ids of this chat's vote panels (one may be showing ⚽ Teams)."""
    from bot_state import _panel_msg_ids
    ids = {m for (c, _n), m in list(_panel_msg_ids.items()) if c == cid}
    try:                      # after a restart the rollcall's record still has it
        ids |= {rc.panel_msg_id for rc in manager.get_rollcalls(cid) if getattr(rc, "panel_msg_id", None)}
    except Exception:
        pass
    return ids


async def _retire(cid: int, msg_id, entry: dict, note: str) -> None:
    """A sheet that is no longer followed must not look live: drop its
    buttons (they'd act on teams it no longer shows) and, on a text one, say
    why. Best effort — the message may be gone. Never under the chat lock.
    Never a vote panel showing ⚽ Teams: stripping it would take away the
    vote buttons and 🔙 Back — the panel's own next redraw takes it back."""
    if msg_id in _panel_ids(cid):
        return
    try:
        text = entry["sig"].split("\x00", 1)[0]
        if entry["kind"] != "pic" and len(split_for_telegram(text + "\n\n" + note)) == 1:
            await bot.edit_message_text(text + "\n\n" + note, cid, msg_id, reply_markup=None)
        else:
            await bot.edit_message_reply_markup(cid, msg_id, reply_markup=None)
    except Exception as e:
        logging.info("Teams sheet not retired (chat=%s msg=%s): %s", cid, msg_id, e)


async def _retire_chat(cid: int) -> None:
    """Teams are off: every followed sheet of this chat stops looking live."""
    for key in [k for k in _live if k[0] == cid]:
        for msg_id, entry in list(_live.pop(key, {}).items()):
            await _retire(cid, msg_id, entry, _NOTE_OFF)


_GONE = ("message to edit not found", "message can't be edited", "message_id_invalid",
         "there is no media in the message", "there is no text in the message")


async def _edit_sheet(cid: int, msg_id: int, kind: str, rc, lv: dict, text: str, markup) -> str:
    """Edit one message in place: 'ok', 'gone' (stop tracking) or 'failed'."""
    try:
        if kind == "pic":
            photo, caption = lineup_svc.picture(rc, lv)
            await bot.edit_message_media(InputMediaPhoto(photo, caption=lineup_svc.fit_caption(caption)),
                                         cid, msg_id, reply_markup=markup)
        else:
            await bot.edit_message_text(text, cid, msg_id, reply_markup=markup)
        return "ok"
    except Exception as e:
        err = str(e).lower()
        if "message is not modified" in err:
            return "ok"
        if any(g in err for g in _GONE):
            return "gone"
        logging.warning("Teams sheet not refreshed (chat=%s msg=%s): %s", cid, msg_id, e)
        return "failed"


async def _redraw_sheets(cid: int, rc_id: int, pics: bool = False) -> None:
    """Redraw the followed text sheets — or, with pics, only the pictures."""
    key = (cid, rc_id)
    if not _live.get(key):
        return
    idx = find_rollcall_index(cid, rc_id, manager)
    if idx is None:
        _live.pop(key, None)             # the game ended; its sheets keep their last state
        return
    if not teams_svc.enabled(cid):
        await _retire_chat(cid)          # teams switched off: no live-looking buttons left
        return
    rc = manager.get_rollcall(cid, idx)
    v = teams_svc.view(rc)
    lv = lineup_svc.view(rc, v)
    url = _web_url(cid, rc_id)
    for msg_id, entry in list(_live.get(key, {}).items()):
        kind = entry["kind"]
        if (kind == "pic") != pics:
            continue
        if kind != "sheet" and not lv.get("available"):
            continue                     # no lineup any more — leave the last one as it was
        text, markup = _content(kind, rc, v, lv, url)
        sig = _sig(text, markup)
        if sig == entry["sig"] or len(split_for_telegram(text)) > 1:
            continue
        result = await _edit_sheet(cid, msg_id, kind, rc, lv, text, markup)
        if result == "ok":
            entry["sig"] = sig
        elif result == "gone":
            _live.get(key, {}).pop(msg_id, None)


async def refresh_sheets(cid: int, rc_id) -> None:
    """Bring every sheet of this game on Telegram up to date — edits only,
    never a new message, never a ping. Call it OUTSIDE the chat lock.
    Overlapping calls (a run of drags on the web) fold into one more redraw."""
    entries = _live.get((cid, rc_id)) if rc_id else None
    if not entries:
        return
    kinds = {e["kind"] for e in entries.values()}
    try:
        if kinds - {"pic"}:
            await chat_outbox.coalesce(("sheets", cid, rc_id),
                                       lambda: _redraw_sheets(cid, rc_id), lambda: _redraw_sheets(cid, rc_id))
        if "pic" in kinds:
            chat_outbox.debounce(("sheetpics", cid, rc_id), lambda: _redraw_pics(cid, rc_id), PIC_SETTLE)
    except Exception:
        logging.exception("teams sheet refresh failed (chat=%s rc=%s)", cid, rc_id)


async def _redraw_pics(cid: int, rc_id: int) -> None:
    try:
        await _redraw_sheets(cid, rc_id, pics=True)
    except Exception:
        logging.exception("lineup picture refresh failed (chat=%s rc=%s)", cid, rc_id)


async def refresh_all_sheets(cid: int) -> None:
    """Every open game's sheets — after a change to what the group plays
    (/sport, web settings), which redraws every sheet at once. With teams
    switched off, the sheets lose their buttons instead."""
    if not teams_svc.enabled(cid):
        await _retire_chat(cid)
        return
    for rc in list(manager.get_rollcalls(cid)):
        await refresh_sheets(cid, getattr(rc, "id", None))
