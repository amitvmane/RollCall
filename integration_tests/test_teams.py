"""
Integration tests for teams (services/teams.py, handlers/teams.py and the
web route). Real SQLite, real handlers, mocked bot API.
"""
import os
import random
from datetime import datetime, timedelta
from unittest.mock import patch

import pytz
from fastapi.testclient import TestClient

import db
from helpers import IntegrationBase, ADMIN_USER, USERS, CHAT_ID
from mock_helpers import get_mock_bot

BOT_TOKEN = "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"


def _svc():
    from services import teams
    return teams


def _sizes(v):
    return [len(t["players"]) for t in v["teams"]]


def _keys(v):
    return sorted(p["key"] for t in v["teams"] for p in t["players"])


def _team_of(v, key):
    return next(t["no"] for t in v["teams"] for p in t["players"] if p["key"] == key)


class _Base(IntegrationBase):

    TEAMS_ON = True

    def setUp(self):
        super().setUp()
        db.get_or_create_chat(CHAT_ID)
        db.update_chat_settings(CHAT_ID, teams_enabled=1 if self.TEAMS_ON else 0)

    def _rc(self):
        return self.mgr.get_rollcalls(CHAT_ID)[0]

    async def _game_with(self, n_members, guest=None):
        await self.start_rc("Sunday Game")
        for u in USERS[:n_members]:
            await self.vote_in(u)
        if guest:
            await self.set_in_for(self.msg(f"/sif {guest}", ADMIN_USER))
        return self._rc()

    def _non_admin_group(self):
        self.mgr.set_admin_rights(CHAT_ID, True)
        get_mock_bot().get_chat_member.return_value.status = "member"


class TestTeamRules(_Base):

    async def test_split_is_even_and_includes_guests(self):
        rc = await self._game_with(6, guest="Ann")
        v = _svc().form(rc, 2, "Admin", actor_id=1, rng=random.Random(1))
        self.assertTrue(v["formed"])
        self.assertEqual(sorted(_sizes(v)), [3, 4])
        expected = sorted([f"u{u['id']}" for u in USERS[:6]] + ["pann"])
        self.assertEqual(_keys(v), expected)

    async def test_three_teams_and_reshuffle_keep_everyone(self):
        rc = await self._game_with(7)
        v = _svc().form(rc, 3, "Admin", actor_id=1, rng=random.Random(2))
        self.assertEqual(sorted(_sizes(v)), [2, 2, 3])
        before = _keys(v)
        v = _svc().reshuffle(rc, "User1", actor_id=1, rng=random.Random(3))
        self.assertEqual(v["count"], 3)
        self.assertEqual(_keys(v), before)

    async def test_needs_two_players(self):
        rc = await self._game_with(1)
        with self.assertRaises(Exception):
            _svc().form(rc, 2, "Admin", actor_id=1)

    async def test_drop_leaves_gap_and_new_player_fills_smallest_team(self):
        rc = await self._game_with(4)
        v = _svc().form(rc, 2, "Admin", actor_id=1, rng=random.Random(4))
        dropped = f"u{USERS[0]['id']}"
        gap_team = _team_of(v, dropped)

        await self.vote_out(USERS[0])
        v = _svc().view(self._rc())
        self.assertNotIn(dropped, _keys(v))
        self.assertEqual(sorted(_sizes(v)), [1, 2], "no reshuffle on a drop")

        await self.vote_in(USERS[5])
        v = _svc().view(self._rc())
        self.assertEqual(_team_of(v, f"u{USERS[5]['id']}"), gap_team)
        self.assertEqual(_sizes(v), [2, 2])

    async def test_waitlist_promotion_takes_the_dropped_slot(self):
        rc = await self._game_with(4)
        rc.inListLimit = 4
        rc.save()
        await self.vote_in(USERS[4])  # waitlisted
        rc = self._rc()
        v = _svc().form(rc, 2, "Admin", actor_id=1, rng=random.Random(5))
        self.assertNotIn(f"u{USERS[4]['id']}", _keys(v), "waitlist is not on the sheet")
        gap_team = _team_of(v, f"u{USERS[1]['id']}")
        await self.vote_out(USERS[1])
        v = _svc().view(self._rc())
        self.assertEqual(_team_of(v, f"u{USERS[4]['id']}"), gap_team)

    async def test_view_does_not_write(self):
        rc = await self._game_with(4)
        _svc().form(rc, 2, "Admin", actor_id=1)
        await self.vote_in(USERS[5])
        _svc().view(self._rc())
        self.assertNotIn(f"u{USERS[5]['id']}", [r["who_key"] for r in db.get_team_rows(rc.id)])
        # The next change saves the reconciled sheet.
        _svc().move(self._rc(), f"u{USERS[1]['id']}", None, "User2", actor_id=1)
        self.assertIn(f"u{USERS[5]['id']}", [r["who_key"] for r in db.get_team_rows(rc.id)])

    async def test_move_cycles_and_targets(self):
        rc = await self._game_with(4)
        v = _svc().form(rc, 2, "Admin", actor_id=1)
        key = f"u{USERS[2]['id']}"
        start = _team_of(v, key)
        v = _svc().move(rc, key, None, "User1", actor_id=1)
        self.assertEqual(_team_of(v, key), start % 2 + 1)
        v = _svc().move(rc, key, start, "User1", actor_id=1)
        self.assertEqual(_team_of(v, key), start)
        with self.assertRaises(Exception):
            _svc().move(rc, "u999999", 1, "User1", actor_id=1)
        with self.assertRaises(Exception):
            _svc().move(rc, key, 3, "User1", actor_id=1)

    async def test_any_member_picks_the_number_of_teams(self):
        rc = await self._game_with(6)
        self.assertEqual(_svc().form(rc, 3, "User1", actor_id=1)["count"], 3)
        self.assertEqual(_svc().form(rc, 2, "User1", actor_id=1)["count"], 2)

    async def test_lock_blocks_changes_and_unlock_reopens(self):
        from exceptions import incorrectParameter, insufficientPermissions
        rc = await self._game_with(4)
        _svc().form(rc, 2, "Admin", actor_id=1)
        with self.assertRaises(insufficientPermissions):
            _svc().set_locked(rc, True, is_admin=False, actor="Admin", actor_id=1)
        v = _svc().set_locked(rc, True, is_admin=True, actor="Admin", actor_id=1)
        self.assertEqual((v["locked"], v["locked_by"]), (True, "admin"))
        with self.assertRaises(incorrectParameter):
            _svc().move(rc, f"u{USERS[0]['id']}", None, "User1", actor_id=1)
        with self.assertRaises(incorrectParameter):
            _svc().reshuffle(rc, "User1", actor_id=1)
        _svc().publish(rc, is_admin=True, actor="Admin", actor_id=1)  # publishing is still allowed
        v = _svc().set_locked(rc, False, is_admin=True, actor="Admin", actor_id=1)
        self.assertFalse(v["locked"])

    async def test_game_time_locks_until_admin_unlocks(self):
        rc = await self._game_with(4)
        _svc().form(rc, 2, "Admin", actor_id=1)
        tz = pytz.timezone(rc.timezone or "Asia/Kolkata")
        rc.finalizeDate = datetime.now(tz).replace(tzinfo=None) - timedelta(minutes=5)
        rc.save()
        v = _svc().view(rc)
        self.assertEqual((v["locked"], v["locked_by"]), (True, "game"))
        v = _svc().set_locked(rc, False, is_admin=True, actor="Admin", actor_id=1)
        self.assertFalse(v["locked"], "an admin unlock overrides the game-time lock")

    async def test_publish_text_lists_every_team(self):
        rc = await self._game_with(4, guest="Ann")
        _svc().form(rc, 2, "Admin", actor_id=1)
        v, text = _svc().publish(rc, is_admin=True, actor="Admin", actor_id=1)
        self.assertIn("Team A", text)
        self.assertIn("Team B", text)
        self.assertIn("Ann", text)
        self.assertIsNotNone(v["published_at"])


class TestTelegramSheet(_Base):

    async def _tap(self, data, user=None):
        from handlers.teams import teams_callback
        get_mock_bot().reset_mock()
        await teams_callback(self.call(data, user))

    def _edited_text(self):
        args = get_mock_bot().edit_message_text.call_args
        return args.args[0] if args.args else args.kwargs.get("text")

    async def test_panel_has_teams_button_and_opens_sheet(self):
        rc = await self._game_with(4)
        from handlers.lifecycle import get_status_keyboard, callback_handler
        markup = await get_status_keyboard(1, CHAT_ID)
        datas = [b.callback_data for b in markup.keyboard]
        self.assertIn(f"btn_teams_1_{rc.id}", datas)
        get_mock_bot().reset_mock()
        await callback_handler(self.call(f"btn_teams_1_{rc.id}", USERS[0]))
        self.assertIn("No teams yet", self._edited_text())

    async def test_form_move_publish_flow(self):
        rc = await self._game_with(4, guest="Ann")
        await self._tap(f"tm:form:{rc.id}:2", USERS[0])
        self.assertIn("Team A", self._edited_text())
        self.assertFalse(get_mock_bot().send_message.called, "forming is silent")

        v = _svc().view(self._rc())
        start = _team_of(v, "pann")
        await self._tap(f"tm:mv:{rc.id}:{_svc().button_token('pann')}", USERS[1])
        self.assertEqual(_team_of(_svc().view(self._rc()), "pann"), start % 2 + 1)
        self.assertFalse(get_mock_bot().send_message.called, "moves are silent")

        await self._tap(f"tm:pub:{rc.id}", USERS[2])
        sent = get_mock_bot().send_message.call_args
        self.assertEqual(sent.args[0], CHAT_ID)
        self.assertIn("Team B", sent.args[1])
        self.assertIn("Published by User3", sent.args[1])

    def _buttons(self):
        m = get_mock_bot().edit_message_text.call_args.kwargs["reply_markup"]
        return {b.text: b.callback_data for b in m.keyboard}

    async def test_swap_picker_trades_two_players_and_keeps_sizes(self):
        rc = await self._game_with(8, guest="Ann")
        await self._tap(f"tm:form:{rc.id}:2", USERS[0])
        sheet = self._buttons()
        self.assertEqual(sheet["🔁 Swap players"], f"tm:sw:{rc.id}:1")
        self.assertFalse(any(d.startswith("tm:mv:") for d in sheet.values()), "no per-player buttons")

        v = _svc().view(self._rc())
        a, b = v["teams"][0]["players"][0], v["teams"][1]["players"][0]
        await self._tap(sheet["🔁 Swap players"], USERS[1])
        self.assertIn("Who swaps? Pick a player from 🔴 Team A", self._edited_text())
        pick = self._buttons()
        self.assertEqual(len([d for d in pick.values() if d.startswith("tm:sp:")]), len(v["teams"][0]["players"]))
        self.assertIn("🔵 Team B ▸", pick)
        self.assertIn("✖ Cancel", pick)

        await self._tap(pick[a["name"][:14]], USERS[1])
        self.assertIn(f"Swap {a['name']}", self._edited_text())
        partner = self._buttons()
        self.assertTrue(all(len(d.encode()) <= 64 for d in partner.values()))
        await self._tap(partner[b["name"][:14]], USERS[1])
        after = _svc().view(self._rc())
        self.assertEqual(_sizes(after), _sizes(v), "a swap keeps the teams even")
        self.assertEqual((_team_of(after, a["key"]), _team_of(after, b["key"])), (2, 1))
        self.assertIn(f"{a['name']} ⇄ {b['name']}", get_mock_bot().answer_callback_query.call_args.args[1])
        self.assertIn("🔁 Swap players", self._buttons(), "back on the sheet after a swap")
        self.assertFalse(get_mock_bot().send_message.called, "swaps are silent")

    async def test_just_move_cancel_and_guest_swap(self):
        rc = await self._game_with(3, guest="Ann")
        await self._tap(f"tm:form:{rc.id}:2", USERS[0])
        v = _svc().view(self._rc())
        tok = _svc().button_token("pann")
        start = _team_of(v, "pann")
        await self._tap(f"tm:sp:{rc.id}:{tok}", USERS[0])
        move = next(d for t, d in self._buttons().items() if t.startswith("➡ Just move Ann"))
        await self._tap(move, USERS[0])
        self.assertEqual(_team_of(_svc().view(self._rc()), "pann"), start % 2 + 1)

        other = next(p["key"] for t in _svc().view(self._rc())["teams"] if t["no"] == start for p in t["players"])
        await self._tap(f"tm:sx:{rc.id}:{tok}:{_svc().button_token(other)}", USERS[0])
        self.assertEqual(_team_of(_svc().view(self._rc()), "pann"), start, "a guest swaps like anyone")

        await self._tap(f"tm:sw:{rc.id}:1", USERS[0])
        await self._tap(f"tm:view:{rc.id}", USERS[0])
        self.assertIn("🔁 Swap players", self._buttons(), "Cancel returns to the sheet")

    async def test_three_teams_partner_tabs(self):
        rc = await self._game_with(6)
        await self._tap(f"tm:form:{rc.id}:3", USERS[0])
        key = _svc().view(self._rc())["teams"][0]["players"][0]["key"]
        await self._tap(f"tm:sp:{rc.id}:{_svc().button_token(key)}", USERS[0])
        self.assertIn("a player from 🔵 Team B", self._edited_text())
        tabs = self._buttons()
        self.assertIn("🟢 Team C ▸", tabs)
        await self._tap(tabs["🟢 Team C ▸"], USERS[0])
        self.assertIn("a player from 🟢 Team C", self._edited_text())

    async def test_swap_refused_when_locked_stale_or_same_team(self):
        rc = await self._game_with(4)
        await self._tap(f"tm:form:{rc.id}:2", USERS[0])
        v = _svc().view(self._rc())
        a, a2 = (p["key"] for p in v["teams"][0]["players"][:2])
        await self._tap(f"tm:sx:{rc.id}:{_svc().button_token(a)}:{_svc().button_token(a2)}", USERS[0])
        self.assertIn("same team", get_mock_bot().answer_callback_query.call_args.args[1])
        await self._tap(f"tm:sp:{rc.id}:u999999", USERS[0])
        self.assertIn("isn't IN", get_mock_bot().answer_callback_query.call_args.args[1])
        _svc().set_locked(self._rc(), True, is_admin=True, actor="Admin", actor_id=1)
        await self._tap(f"tm:sw:{rc.id}:1", USERS[0])
        self.assertIn("locked", get_mock_bot().answer_callback_query.call_args.args[1])
        self.assertFalse(get_mock_bot().edit_message_text.called)

    async def test_stale_partner_list_redraws_instead_of_swapping_backwards(self):
        rc = await self._game_with(4)
        await self._tap(f"tm:form:{rc.id}:2", USERS[0])
        v = _svc().view(self._rc())
        a, b = v["teams"][0]["players"][0], v["teams"][1]["players"][0]
        await self._tap(f"tm:sp:{rc.id}:{_svc().button_token(a['key'])}", USERS[0])
        stale = self._buttons()[b["name"][:14]]
        self.assertTrue(stale.endswith(":2"), stale)
        # Someone else moves B onto A's team while this list is on screen.
        _svc().move(self._rc(), b["key"], 1, "Other", actor_id=1)
        _svc().move(self._rc(), a["key"], 2, "Other", actor_id=1)
        before = _svc().view(self._rc())
        await self._tap(stale, USERS[0])
        self.assertEqual(_svc().view(self._rc())["teams"], before["teams"], "nothing swapped")
        self.assertIn("teams changed", get_mock_bot().answer_callback_query.call_args.args[1])
        self.assertIn("Who swaps?", self._edited_text())
        # A partner button posted before the team number rode along still works.
        await self._tap(f"tm:sx:{rc.id}:{_svc().button_token(a['key'])}:{_svc().button_token(b['key'])}",
                        USERS[0])
        self.assertEqual(_team_of(_svc().view(self._rc()), a["key"]), 1)

    async def test_namesakes_and_blank_names_get_distinct_labels(self):
        from handlers.teams import pick_screen
        v = {"teams": [{"no": 1, "label": "A", "emoji": "🔴", "players": [
                {"key": "u1", "name": "Rahul"}, {"key": "u2", "name": "Rahul"},
                {"key": "u3", "name": "Christopher Jones"}, {"key": "u4", "name": "Christopher James"},
                {"key": "u5", "name": ""}]},
               {"no": 2, "label": "B", "emoji": "🔵", "players": []}],
             "formed": True, "locked": False, "locked_by": None, "count": 2, "players_in": 5}
        rc = await self._game_with(1)
        labels = [b.text for b in pick_screen(rc, v, 1)[1].keyboard][:5]
        self.assertEqual(labels, ["Rahul", "Rahul (2)", "Christopher Jo", "Christopher Ja", "?"])

    async def test_old_picker_past_the_button_cap_is_refused(self):
        rc = await self._game_with(4)
        await self._tap(f"tm:form:{rc.id}:2", USERS[0])
        with patch("handlers.teams._MAX_MOVE_BUTTONS", 1):
            await self._tap(f"tm:sw:{rc.id}:1", USERS[0])
        self.assertIn("web page", get_mock_bot().answer_callback_query.call_args.args[1])
        self.assertFalse(get_mock_bot().edit_message_text.called)

    async def test_non_admin_cannot_lock_or_publish_but_picks_the_count(self):
        rc = await self._game_with(4)
        await self._tap(f"tm:form:{rc.id}:2", USERS[0])
        self._non_admin_group()
        await self._tap(f"tm:lock:{rc.id}", USERS[0])
        alert = get_mock_bot().answer_callback_query.call_args
        self.assertIn("Only an admin", alert.args[1])
        self.assertFalse(_svc().view(self._rc())["locked"])
        get_mock_bot().reset_mock()
        await self._tap(f"tm:pub:{rc.id}", USERS[0])
        self.assertIn("Only an admin can publish", get_mock_bot().answer_callback_query.call_args.args[1])
        self.assertFalse(get_mock_bot().send_message.called, "nothing posted to the group")
        self.assertIsNone(_svc().view(self._rc())["published_at"])
        await self._tap(f"tm:form:{rc.id}:3", USERS[0])
        self.assertEqual(_svc().view(self._rc())["count"], 3)

    async def test_teams_command_posts_the_sheet(self):
        from handlers.teams import teams_cmd
        await teams_cmd(self.msg("/teams", USERS[0]))
        self.assertTrue(any("No rollcall is open" in t for t in self.sent_texts()), self.sent_texts())
        rc = await self._game_with(3)
        get_mock_bot().reset_mock()
        await teams_cmd(self.msg("/teams", USERS[0]))
        sent = get_mock_bot().send_message.call_args
        self.assertIn("Teams — Sunday Game", sent.args[1])
        datas = [b.callback_data for b in sent.kwargs["reply_markup"].keyboard]
        self.assertIn(f"tm:form:{rc.id}:2", datas)
        get_mock_bot().reset_mock()
        await teams_cmd(self.msg("/teams ::5", USERS[0]))
        self.assertIn("::5", " ".join(self.sent_texts()))

    async def test_forged_rollcall_id_is_refused(self):
        rc = await self._game_with(2)
        await self._tap(f"tm:form:{rc.id + 999}:2", USERS[0])
        alert = get_mock_bot().answer_callback_query.call_args
        self.assertIn("ended", alert.args[1])
        self.assertEqual(db.get_team_rows(rc.id), [])


class TestWebTeams(_Base):

    def setUp(self):
        super().setUp()
        from api.main import app
        from api.rate_limit import reset_buckets_for_tests
        reset_buckets_for_tests()
        self.client = TestClient(app)
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": BOT_TOKEN}))
        self.token = db.get_or_create_chat(CHAT_ID).get("group_web_token")
        if not self.token:
            from services.web import get_group_web_token
            self.token = get_group_web_token(CHAT_ID)

    def _hdr(self, uid):
        from api.identity import issue_identity_token
        return {"X-Identity-Token": issue_identity_token(uid)}

    def _post(self, rc_id, body, uid=None):
        return self.client.post(f"/api/v1/web/group/{self.token}/rollcalls/{rc_id}/teams",
                                json=body, headers=self._hdr(uid) if uid else {})

    async def test_member_flow_and_page_shows_teams(self):
        rc = await self._game_with(4)
        self.assertEqual(self._post(rc.id, {"action": "form", "count": 2}).status_code, 401)
        r = self._post(rc.id, {"action": "form", "count": 2}, USERS[0]["id"])
        self.assertEqual(r.status_code, 200, r.text)
        key = f"u{USERS[3]['id']}"
        target = _team_of(r.json(), key) % 2 + 1
        r = self._post(rc.id, {"action": "move", "who_key": key, "team_no": target}, USERS[1]["id"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(_team_of(r.json(), key), target)

        page = self.client.get(f"/api/v1/web/group/{self.token}").json()
        self.assertTrue(page["rollcalls"][0]["teams"]["formed"])

        get_mock_bot().reset_mock()
        r = self._post(rc.id, {"action": "publish"}, USERS[2]["id"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("Team A", get_mock_bot().send_message.call_args.args[1])

    async def test_web_change_refreshes_the_sheets_in_telegram(self):
        # Arranging on the web brings the game's sheets in the chat up to
        # date (handlers.teams.refresh_sheets edits them in place, no ping).
        from unittest.mock import AsyncMock
        rc = await self._game_with(4)
        with patch("handlers.teams.refresh_sheets", new=AsyncMock()) as refresh:
            r = self._post(rc.id, {"action": "form", "count": 2}, USERS[0]["id"])
            self.assertEqual(r.status_code, 200, r.text)
        refresh.assert_called_once_with(CHAT_ID, rc.id)

    async def test_web_swap(self):
        rc = await self._game_with(4)
        v = self._post(rc.id, {"action": "form", "count": 2}, USERS[0]["id"]).json()
        a, b = v["teams"][0]["players"][0], v["teams"][1]["players"][0]
        r = self._post(rc.id, {"action": "swap", "who_key": a["key"], "with_key": b["key"]}, USERS[1]["id"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((_team_of(r.json(), a["key"]), _team_of(r.json(), b["key"])), (2, 1))
        self.assertEqual(r.json()["message"], f"{a['name']} ⇄ {b['name']}.")
        r = self._post(rc.id, {"action": "swap", "who_key": a["key"]}, USERS[1]["id"])
        self.assertEqual(r.status_code, 409)

    async def test_publish_needs_web_admin_count_does_not(self):
        rc = await self._game_with(6)
        self._non_admin_group()
        r = self._post(rc.id, {"action": "form", "count": 3}, USERS[0]["id"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["count"], 3)
        get_mock_bot().reset_mock()
        r = self._post(rc.id, {"action": "publish"}, USERS[0]["id"])
        self.assertEqual(r.status_code, 403, r.text)
        self.assertFalse(get_mock_bot().send_message.called)

    async def test_lock_needs_web_admin(self):
        rc = await self._game_with(4)
        self._post(rc.id, {"action": "form", "count": 2}, USERS[0]["id"])
        self._non_admin_group()
        r = self._post(rc.id, {"action": "lock"}, USERS[0]["id"])
        self.assertEqual(r.status_code, 403, r.text)
        get_mock_bot().get_chat_member.return_value.status = "administrator"
        r = self._post(rc.id, {"action": "lock"}, ADMIN_USER["id"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["locked"])
        r = self._post(rc.id, {"action": "reshuffle"}, USERS[0]["id"])
        self.assertEqual(r.status_code, 409)

    async def test_off_hides_the_card_and_refuses(self):
        rc = await self._game_with(4)
        db.update_chat_settings(CHAT_ID, teams_enabled=0)
        page = self.client.get(f"/api/v1/web/group/{self.token}").json()
        self.assertIsNone(page["rollcalls"][0]["teams"])
        self.assertFalse(page["teams_enabled"])
        r = self._post(rc.id, {"action": "form", "count": 2}, USERS[0]["id"])
        self.assertEqual(r.status_code, 409)

    def test_settings_switch(self):
        from api.identity import issue_identity_token
        get_mock_bot().get_chat_member.return_value.status = "administrator"
        db.update_chat_settings(CHAT_ID, teams_enabled=0)
        r = self.client.patch(f"/api/v1/web/group/{self.token}/settings",
                              json={"id_token": issue_identity_token(ADMIN_USER["id"]), "teams_enabled": True})
        self.assertEqual(r.status_code, 204, r.text)
        self.assertTrue(_svc().enabled(CHAT_ID))
        self.assertTrue(self.client.get(f"/api/v1/web/group/{self.token}").json()["teams_enabled"])

    async def test_other_rollcall_is_404(self):
        rc = await self._game_with(2)
        r = self._post(rc.id + 999, {"action": "form", "count": 2}, USERS[0]["id"])
        self.assertEqual(r.status_code, 404)


class TestOptIn(_Base):
    """Teams are off until an admin turns them on (chats.teams_enabled)."""

    TEAMS_ON = False

    async def test_off_by_default_everywhere(self):
        from handlers.teams import teams_cmd, teams_callback
        from handlers.lifecycle import get_status_keyboard
        self.assertFalse(_svc().enabled(CHAT_ID))
        rc = await self._game_with(4)
        datas = [b.callback_data for b in (await get_status_keyboard(1, CHAT_ID)).keyboard]
        self.assertNotIn(f"btn_teams_1_{rc.id}", datas, "no Teams button while off")

        get_mock_bot().reset_mock()
        await teams_cmd(self.msg("/teams", USERS[0]))
        self.assertIn("Teams are off", get_mock_bot().send_message.call_args.args[1])

        get_mock_bot().reset_mock()
        await teams_callback(self.call(f"tm:form:{rc.id}:2", USERS[0]))
        self.assertIn("Teams are off", get_mock_bot().answer_callback_query.call_args.args[1])
        self.assertEqual(db.get_team_rows(rc.id), [])
        with self.assertRaises(Exception):
            _svc().form(rc, 2, "Admin", actor_id=1)

    async def test_admin_turns_on_and_off(self):
        from handlers.teams import teams_cmd
        from handlers.lifecycle import get_status_keyboard
        rc = await self._game_with(4)
        self._non_admin_group()
        await teams_cmd(self.msg("/teams on", USERS[0]))
        self.assertFalse(_svc().enabled(CHAT_ID), "members can't turn teams on in an admin-locked group")

        get_mock_bot().get_chat_member.return_value.status = "administrator"
        get_mock_bot().reset_mock()
        await teams_cmd(self.msg("/teams on", ADMIN_USER))
        self.assertTrue(_svc().enabled(CHAT_ID))
        self.assertIn("Teams on", get_mock_bot().send_message.call_args_list[0].args[1])
        datas = [b.callback_data for b in (await get_status_keyboard(1, CHAT_ID)).keyboard]
        self.assertIn(f"btn_teams_1_{rc.id}", datas)

        await teams_cmd(self.msg("/teams off", ADMIN_USER))
        self.assertFalse(_svc().enabled(CHAT_ID))


class TestStillVoting(_Base):
    """Teams made while people are still voting follow the IN list."""

    async def test_late_voters_are_spread_over_the_smallest_teams(self):
        rc = await self._game_with(2)
        v = _svc().form(rc, 2, "Admin", actor_id=1)
        self.assertEqual(_sizes(v), [1, 1])
        for u in USERS[2:7]:
            await self.vote_in(u)
        v = _svc().view(self._rc())
        self.assertEqual(sorted(_sizes(v)), [3, 4], "5 late IN votes fill both teams evenly")
        self.assertEqual(len(_keys(v)), 7)

    async def test_maybe_and_out_never_join(self):
        rc = await self._game_with(2)
        _svc().form(rc, 2, "Admin", actor_id=1)
        await self.vote_maybe(USERS[3])
        await self.vote_out(USERS[4])
        v = _svc().view(self._rc())
        self.assertEqual(_keys(v), sorted([f"u{USERS[0]['id']}", f"u{USERS[1]['id']}"]))

    async def test_view_shows_how_many_are_in_before_teams_exist(self):
        rc = await self._game_with(3)
        v = _svc().view(rc)
        self.assertFalse(v["formed"])
        self.assertEqual(v["players_in"], 3)


class TestParallelRollcalls(_Base):
    """Two open rollcalls keep separate teams on every surface."""

    async def _two_games(self):
        await self.start_rc("Morning")
        await self.start_rc("Evening")
        for u in USERS[:4]:
            await self.vote_in(u, rc_suffix="::1")
        for u in USERS[4:8]:
            await self.vote_in(u, rc_suffix="::2")
        rcs = self.mgr.get_rollcalls(CHAT_ID)
        return rcs[0], rcs[1]

    async def test_each_rollcall_has_its_own_sheet(self):
        a, b = await self._two_games()
        va = _svc().form(a, 2, "Admin", actor_id=1)
        vb = _svc().form(b, 3, "Admin", actor_id=1)
        self.assertEqual(_keys(va), sorted(f"u{u['id']}" for u in USERS[:4]))
        self.assertEqual(_keys(vb), sorted(f"u{u['id']}" for u in USERS[4:8]))
        self.assertEqual((va["count"], vb["count"]), (2, 3))

        before_a = db.get_team_rows(a.id)
        key = f"u{USERS[5]['id']}"
        _svc().move(b, key, None, "User1", actor_id=1)
        _svc().reshuffle(b, "User1", actor_id=1)
        self.assertEqual(db.get_team_rows(a.id), before_a, "changing B never touches A")

        await self.vote_in(USERS[8], rc_suffix="::2")
        self.assertNotIn(f"u{USERS[8]['id']}", _keys(_svc().view(self.mgr.get_rollcalls(CHAT_ID)[0])))
        self.assertIn(f"u{USERS[8]['id']}", _keys(_svc().view(self.mgr.get_rollcalls(CHAT_ID)[1])))

    async def test_same_person_in_both_games_is_on_both_sheets(self):
        a, b = await self._two_games()
        await self.vote_in(USERS[0], rc_suffix="::2")
        b = self.mgr.get_rollcalls(CHAT_ID)[1]
        _svc().form(a, 2, "Admin", actor_id=1)
        _svc().form(b, 2, "Admin", actor_id=1)
        key = f"u{USERS[0]['id']}"
        _svc().move(b, key, 1, "User1", actor_id=1)
        _svc().move(a, key, 2, "User1", actor_id=1)
        self.assertEqual(_team_of(_svc().view(self.mgr.get_rollcalls(CHAT_ID)[0]), key), 2)
        self.assertEqual(_team_of(_svc().view(self.mgr.get_rollcalls(CHAT_ID)[1]), key), 1)

    async def test_telegram_buttons_and_command_address_one_rollcall(self):
        from handlers.teams import teams_cmd, teams_callback
        a, b = await self._two_games()
        get_mock_bot().reset_mock()
        await teams_cmd(self.msg("/teams ::2", USERS[0]))
        sent = get_mock_bot().send_message.call_args
        self.assertIn("Teams — Evening", sent.args[1])
        datas = [x.callback_data for x in sent.kwargs["reply_markup"].keyboard]
        self.assertTrue(all(f":{b.id}" in d for d in datas if d.startswith("tm:")))

        await teams_callback(self.call(f"tm:form:{b.id}:2", USERS[0]))
        self.assertEqual(db.get_team_rows(a.id), [])
        self.assertEqual(len(db.get_team_rows(b.id)), 4)

        # A guest/member token from game B can't move anyone in game A.
        _svc().form(a, 2, "Admin", actor_id=1)
        before_a = db.get_team_rows(a.id)
        await teams_callback(self.call(f"tm:mv:{a.id}:u{USERS[5]['id']}", USERS[0]))
        self.assertEqual(db.get_team_rows(a.id), before_a)

    async def test_web_addresses_the_rollcall_in_the_url(self):
        from api.main import app
        from api.rate_limit import reset_buckets_for_tests
        from api.identity import issue_identity_token
        reset_buckets_for_tests()
        client = TestClient(app)
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": BOT_TOKEN}))
        token = db.get_or_create_chat(CHAT_ID).get("group_web_token")
        if not token:
            from services.web import get_group_web_token
            token = get_group_web_token(CHAT_ID)
        hdr = {"X-Identity-Token": issue_identity_token(USERS[0]["id"])}
        a, b = await self._two_games()
        r = client.post(f"/api/v1/web/group/{token}/rollcalls/{b.id}/teams",
                        json={"action": "form", "count": 2}, headers=hdr)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(db.get_team_rows(a.id), [])
        # Moving a game-B player through game A's URL is refused.
        _svc().form(a, 2, "Admin", actor_id=1)
        r = client.post(f"/api/v1/web/group/{token}/rollcalls/{a.id}/teams",
                        json={"action": "move", "who_key": f"u{USERS[5]['id']}", "team_no": 1}, headers=hdr)
        self.assertEqual(r.status_code, 409)
        page = client.get(f"/api/v1/web/group/{token}").json()
        by_id = {r["rollcall_id"]: r for r in page["rollcalls"]}
        self.assertEqual(sorted(p["key"] for t in by_id[b.id]["teams"]["teams"] for p in t["players"]),
                         sorted(f"u{u['id']}" for u in USERS[4:8]))


class TestLockedReplacement(_Base):

    async def test_drop_while_locked_is_replaced_from_the_waitlist(self):
        rc = await self._game_with(4)
        rc.inListLimit = 4
        rc.save()
        await self.vote_in(USERS[4])  # waitlisted
        rc = self._rc()
        v = _svc().form(rc, 2, "Admin", actor_id=1, rng=random.Random(7))
        gap_team = _team_of(v, f"u{USERS[2]['id']}")
        _svc().set_locked(rc, True, is_admin=True, actor="Admin", actor_id=1)

        await self.vote_out(USERS[2])
        v = _svc().view(self._rc())
        self.assertTrue(v["locked"], "a drop doesn't unlock the teams")
        self.assertNotIn(f"u{USERS[2]['id']}", _keys(v))
        self.assertEqual(_team_of(v, f"u{USERS[4]['id']}"), gap_team,
                         "the promoted player takes the dropped player's team")
        self.assertEqual(_sizes(v), [2, 2])


class TestEndSummary(_Base):

    def _summary(self):
        return " ".join(self.sent_texts())

    async def test_teams_replace_the_in_list(self):
        rc = await self._game_with(4, guest="Ann")
        _svc().form(rc, 2, "Admin", actor_id=1)
        await self.vote_out(USERS[5])
        get_mock_bot().reset_mock()
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        text = self._summary()
        self.assertIn("Teams:", text)
        self.assertIn("🔴 Team A", text)
        self.assertIn("🔵 Team B", text)
        self.assertIn("Ann", text)
        self.assertNotIn("In:\n", text, "the IN list is replaced by the teams")
        self.assertIn("Out:\n", text, "OUT is still listed")

    async def test_no_teams_keeps_the_usual_summary(self):
        await self._game_with(3)
        get_mock_bot().reset_mock()
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        text = self._summary()
        self.assertIn("In:\n1. ", text)
        self.assertNotIn("Teams:", text)

    async def test_teams_turned_off_keeps_the_usual_summary(self):
        rc = await self._game_with(3)
        _svc().form(rc, 2, "Admin", actor_id=1)
        db.update_chat_settings(CHAT_ID, teams_enabled=0)
        get_mock_bot().reset_mock()
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        self.assertNotIn("Teams:", self._summary())


class TestVacancies(_Base):
    """A drop leaves an empty spot on that team; the next person IN — by
    vote, /sif or waitlist, however much later — fills it."""

    async def _uneven(self):
        # A deliberately uneven sheet (5 v 2) made by hand, so "smallest
        # team" and "the team that lost a player" are different answers.
        rc = await self._game_with(7)
        _svc().form(rc, 2, "Admin", actor_id=1, rng=random.Random(1))
        for u in USERS[:7]:
            _svc().move(self._rc(), f"u{u['id']}", 1, "Admin", actor_id=1)
        for u in USERS[5:7]:
            _svc().move(self._rc(), f"u{u['id']}", 2, "Admin", actor_id=1)
        self.assertEqual(_sizes(_svc().view(self._rc())), [5, 2])

    async def test_later_in_vote_fills_the_dropped_players_team(self):
        await self._uneven()
        await self.vote_out(USERS[0])            # leaves Team A
        _svc().move(self._rc(), f"u{USERS[1]['id']}", 1, "Admin", actor_id=1)  # an unrelated change in between
        await self.vote_in(USERS[8])             # much later
        v = _svc().view(self._rc())
        self.assertEqual(_team_of(v, f"u{USERS[8]['id']}"), 1, "fills A's empty spot, not the smaller B")
        self.assertEqual(_sizes(v), [5, 2])

    async def test_later_sif_guest_fills_the_spot(self):
        await self._uneven()
        await self.vote_out(USERS[1])
        await self.set_in_for(self.msg("/sif Zed", ADMIN_USER))
        v = _svc().view(self._rc())
        self.assertEqual(_team_of(v, "pzed"), 1)

    async def test_spot_is_filled_once_then_smallest_team(self):
        await self._uneven()
        await self.vote_out(USERS[0])
        await self.vote_in(USERS[8])
        await self.vote_in(USERS[9])
        v = _svc().view(self._rc())
        self.assertEqual(_team_of(v, f"u{USERS[8]['id']}"), 1)
        self.assertEqual(_team_of(v, f"u{USERS[9]['id']}"), 2, "no vacancy left: smallest team")

    async def test_returning_player_goes_back_to_their_team(self):
        await self._uneven()
        await self.vote_out(USERS[6])            # from Team B
        await self.vote_in(USERS[6])
        self.assertEqual(_team_of(_svc().view(self._rc()), f"u{USERS[6]['id']}"), 2)

    async def test_works_while_locked(self):
        await self._uneven()
        _svc().set_locked(self._rc(), True, is_admin=True, actor="Admin", actor_id=1)
        await self.vote_out(USERS[2])
        await self.vote_in(USERS[8])
        v = _svc().view(self._rc())
        self.assertTrue(v["locked"])
        self.assertEqual(_team_of(v, f"u{USERS[8]['id']}"), 1)

    async def test_reshuffle_clears_old_spots(self):
        await self._uneven()
        await self.vote_out(USERS[0])
        _svc().reshuffle(self._rc(), "Admin", actor_id=1, rng=random.Random(2))
        keys = [r["who_key"] for r in db.get_team_rows(self._rc().id)]
        self.assertNotIn(f"u{USERS[0]['id']}", keys)


def test_team_sheet_numbers_players_per_team():
    """Players are numbered 1, 2, 3… within each team — not bulleted."""
    from types import SimpleNamespace
    teams = _svc()
    v = {"formed": True, "locked": False, "locked_by": None, "teams": [
        {"emoji": "🔴", "label": "A", "players": [{"name": "Ravi"}, {"name": "Priya"}]},
        {"emoji": "🔵", "label": "B", "players": [{"name": "Sam"}]},
        {"emoji": "🟢", "label": "C", "players": []},
    ]}
    text = teams.render_text(SimpleNamespace(title="Sunday"), v)
    assert "1. Ravi\n2. Priya" in text
    assert "Team B · 1 player\n1. Sam" in text       # numbering restarts per team
    assert "Team C · 0 players\n—" in text
    assert "•" not in text


from exceptions import incorrectParameter, insufficientPermissions  # noqa: E402


class TestPublishedVersions(_Base):
    """Each publish is saved; anyone who may edit restores one while the
    teams are unlocked (the undo for a mistaken reshuffle or a prank). At
    most db.TEAM_VERSIONS_KEPT are kept, admins clear them, and they go when
    the rollcall ends. Every team change is in the activity log."""

    def _pub(self, rc, who="Admin", uid=1):
        return _svc().publish(rc, True, who, actor_id=uid)

    def _sheet(self):
        v = _svc().view(self._rc())
        return {p["key"]: t["no"] for t in v["teams"] for p in t["players"]}

    def _log(self):
        with db._cursor() as c:
            c.execute(f"SELECT admin_id, admin_name, details FROM admin_actions "
                      f"WHERE chat_id = {db.ph()} AND action_type = 'teams' ORDER BY id", (CHAT_ID,))
            return [(int(r["admin_id"]), r["admin_name"], r["details"]) for r in c.fetchall()]

    async def test_restore_undoes_a_reshuffle(self):
        rc = await self._game_with(8)
        _svc().form(rc, 2, "Admin", actor_id=1, rng=random.Random(1))
        v, text = self._pub(self._rc())
        self.assertEqual(v["published"]["no"], 1)
        self.assertIn("📌 Version 1", text)
        published = self._sheet()
        _svc().reshuffle(self._rc(), "Prankster", actor_id=7, rng=random.Random(99))
        self.assertNotEqual(self._sheet(), published, "the reshuffle changed the teams")
        saved = _svc().versions(self._rc())
        self.assertEqual([s["no"] for s in saved], [1])
        self.assertTrue(saved[0]["changes"], "the picker says what restoring would change")
        v = _svc().restore(self._rc(), 1, "User2", actor_id=USERS[1]["id"])
        self.assertEqual(v["restored"], 1)
        self.assertEqual(self._sheet(), published)
        self.assertEqual(_svc().versions(self._rc())[0]["changes"], [], "now the same as v1")
        log = self._log()
        self.assertIn((7, "Prankster", "reshuffled the teams"), log)
        self.assertIn((USERS[1]["id"], "User2", "restored the teams to v1"), log)
        self.assertIn((1, "Admin", "published the teams (v1)"), log)
        from services import activity
        feed = [e["text"] for e in activity.feed(CHAT_ID)]
        self.assertIn("👥 Prankster reshuffled the teams for 'Sunday Game'", feed)

    async def test_republish_says_what_changed(self):
        rc = await self._game_with(4)
        _svc().form(rc, 2, "Admin", actor_id=1, rng=random.Random(1))
        self._pub(self._rc())
        v, text = self._pub(self._rc())
        self.assertIn("📌 Version 2 — no changes since the last one", text)
        key = f"u{USERS[0]['id']}"
        start = _team_of(_svc().view(self._rc()), key)
        _svc().move(self._rc(), key, start % 2 + 1, "Admin", actor_id=1)
        v, text = self._pub(self._rc())
        self.assertEqual(v["published"]["no"], 3)
        self.assertIn(f"📌 Version 3 — changes: User1 {'AB'[start - 1]} → {'AB'[start % 2]}", text)

    async def test_only_the_newest_are_kept(self):
        rc = await self._game_with(4)
        _svc().form(rc, 2, "Admin", actor_id=1)
        for _ in range(db.TEAM_VERSIONS_KEPT + 3):
            self._pub(self._rc())
        nos = [s["no"] for s in _svc().versions(self._rc())]
        self.assertEqual(len(nos), db.TEAM_VERSIONS_KEPT)
        self.assertEqual(nos[0], db.TEAM_VERSIONS_KEPT + 3, "newest first, numbering carries on")
        with self.assertRaises(incorrectParameter):
            _svc().restore(self._rc(), 1, "Admin", actor_id=1)     # pruned

    async def test_locked_teams_cannot_be_restored(self):
        rc = await self._game_with(4)
        _svc().form(rc, 2, "Admin", actor_id=1)
        self._pub(self._rc())
        _svc().set_locked(self._rc(), True, True, "Admin", actor_id=1)
        with self.assertRaises(incorrectParameter):
            _svc().restore(self._rc(), 1, "User1", actor_id=USERS[0]["id"])
        with self.assertRaises(incorrectParameter):
            _svc().restore(self._rc(), "x", "User1", actor_id=USERS[0]["id"])

    async def test_clearing_is_for_admins(self):
        rc = await self._game_with(4)
        _svc().form(rc, 2, "Admin", actor_id=1)
        self._pub(self._rc())
        self._pub(self._rc())
        with self.assertRaises(insufficientPermissions):
            _svc().clear_versions(self._rc(), False, "User1", actor_id=USERS[0]["id"])
        self.assertEqual(_svc().clear_versions(self._rc(), True, "Admin", actor_id=1), 2)
        self.assertEqual(_svc().versions(self._rc()), [])
        self.assertEqual(_svc().view(self._rc())["versions_saved"], 0)
        self.assertEqual(self._pub(self._rc())[0]["published"]["no"], 3,
                         "numbers never restart, so the chat never gets a second 'Version 1'")

    async def test_versions_go_when_the_rollcall_ends(self):
        rc = await self._game_with(4)
        _svc().form(rc, 2, "Admin", actor_id=1)
        self._pub(self._rc())
        rid = self._rc().id
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        self.assertEqual(db.list_team_versions(rid), [])

    async def test_restore_with_someone_gone_and_someone_new(self):
        """A player who left IN since the publish leaves an empty spot; the
        one IN since fills it — the usual vacancy rule, nobody stranded."""
        rc = await self._game_with(6)
        _svc().form(rc, 2, "Admin", actor_id=1, rng=random.Random(3))
        self._pub(self._rc())
        gone = f"u{USERS[0]['id']}"
        gone_team = _team_of(_svc().view(self._rc()), gone)
        await self.vote_out(USERS[0])
        await self.vote_in(USERS[6])
        _svc().reshuffle(self._rc(), "User3", actor_id=USERS[2]["id"], rng=random.Random(4))
        v = _svc().restore(self._rc(), 1, "User3", actor_id=USERS[2]["id"])
        keys = _keys(v)
        self.assertNotIn(gone, keys)
        self.assertIn(f"u{USERS[6]['id']}", keys)
        self.assertEqual(_team_of(v, f"u{USERS[6]['id']}"), gone_team, "the newcomer takes the empty spot")
        self.assertEqual(sorted(_sizes(v)), [3, 3])

    async def test_restore_brings_back_pitch_spots_and_formation(self):
        db.update_chat_settings(CHAT_ID, sport="football")
        rc = await self._game_with(10)
        _svc().form(rc, 2, "Admin", actor_id=1, rng=random.Random(1))
        from services import lineup
        lv = lineup.view(self._rc())
        formation = lv["teams"][0]["formation"]
        spots = {r["who_key"]: r["position"] for r in db.get_team_rows(self._rc().id)}
        self._pub(self._rc())
        lineup.clear(self._rc(), "Prankster")
        other = [f for f in lineup.formations_for("football", lv["side"]) if f != formation][0]
        lineup.set_formation(self._rc(), 1, other, "Prankster")
        _svc().restore(self._rc(), 1, "Admin", actor_id=1)
        self.assertEqual({r["who_key"]: r["position"] for r in db.get_team_rows(self._rc().id)}, spots)
        self.assertEqual(lineup.view(self._rc())["teams"][0]["formation"], formation)


class TestPublishedVersionsSurfaces(_Base):
    _hdr, _post = TestWebTeams._hdr, TestWebTeams._post

    def setUp(self):
        super().setUp()
        from api.main import app
        from api.rate_limit import reset_buckets_for_tests
        from services.web import get_group_web_token
        reset_buckets_for_tests()
        self.client = TestClient(app)
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": BOT_TOKEN}))
        self.token = get_group_web_token(CHAT_ID)

    async def test_telegram_versions_screen_restore_and_clear(self):
        rc = await self._game_with(6)
        tg = TestTelegramSheet
        await tg._tap(self, f"tm:form:{rc.id}:2", USERS[0])
        self.assertNotIn("🕘 Versions (1)", tg._buttons(self), "nothing saved yet")
        await tg._tap(self, f"tm:pub:{rc.id}", USERS[0])
        published = {p["key"]: t["no"] for t in _svc().view(self._rc())["teams"] for p in t["players"]}

        def split():
            return sorted(sorted(p["key"] for p in t["players"]) for t in _svc().view(self._rc())["teams"])
        before = split()
        for _ in range(20):      # a reshuffle can land on the published split (1 in 20)
            await tg._tap(self, f"tm:shuf:{rc.id}", USERS[1])
            if split() != before:
                break
        self.assertEqual(tg._buttons(self)["🕘 Versions (1)"], f"tm:vers:{rc.id}")
        await tg._tap(self, f"tm:vers:{rc.id}", USERS[1])
        self.assertIn("v1 · User1", tg._edited_text(self))
        # The game's last team changes, newest first (same list as the web).
        shown = tg._edited_text(self).split("📝 Last changes:")[1]
        self.assertIn("• User2 reshuffled the teams", shown)
        self.assertIn("• User1 made 2 teams", shown)
        self.assertLess(shown.index("reshuffled"), shown.index("made 2 teams"))
        self.assertEqual(tg._buttons(self)["↩ Restore v1"], f"tm:rv:{rc.id}:1")
        await tg._tap(self, f"tm:rv:{rc.id}:1", USERS[2])
        now = {p["key"]: t["no"] for t in _svc().view(self._rc())["teams"] for p in t["players"]}
        self.assertEqual(now, published)
        self.assertFalse(get_mock_bot().send_message.called, "a restore is silent, like a move")
        self._non_admin_group()
        await tg._tap(self, f"tm:vclr:{rc.id}", USERS[3])
        self.assertTrue(get_mock_bot().answer_callback_query.call_args.kwargs.get("show_alert"))
        self.assertEqual(len(db.list_team_versions(rc.id)), 1, "a member can't clear")

    async def test_versions_screen_drops_the_change_list_before_telegrams_limit(self):
        from handlers import teams as tg_teams
        rc = await self._game_with(6)
        _svc().form(self._rc(), 2, actor="User1", actor_id=USERS[0]["id"])
        _svc().publish(self._rc(), True, "User1", actor_id=USERS[0]["id"])
        v = _svc().view(self._rc())
        text, _ = tg_teams.versions_screen(self._rc(), v)
        self.assertIn("📝 Last changes:", text)
        with patch.object(_svc(), "render_text", return_value="x" * 3900):
            text, _ = tg_teams.versions_screen(self._rc(), v)
        self.assertNotIn("📝 Last changes:", text)
        self.assertLessEqual(len(text), 4096)
        self.assertTrue(rc)

    async def test_web_lists_restores_and_clears(self):
        rc = await self._game_with(6)
        self._post(rc.id, {"action": "form", "count": 2}, USERS[0]["id"])
        r = self._post(rc.id, {"action": "publish"}, USERS[0]["id"])
        self.assertIn("version 1", r.json()["message"])
        r = self._post(rc.id, {"action": "reshuffle"}, USERS[1]["id"])
        vs = r.json()["versions"]
        self.assertEqual([v["no"] for v in vs], [1])
        page = self.client.get(f"/api/v1/web/group/{self.token}").json()
        self.assertEqual(page["rollcalls"][0]["teams"]["versions"][0]["no"], 1)
        log = page["rollcalls"][0]["teams"]["changes_log"]
        self.assertEqual([(c["by"], c["text"]) for c in log][:3],
                         [("User2", "reshuffled the teams"), ("User1", "published the teams (v1)"),
                          ("User1", "made 2 teams")])
        self.assertEqual(log, _svc().recent_changes(self._rc()), "the same list Telegram shows")
        r = self._post(rc.id, {"action": "restore", "version": 1}, USERS[2]["id"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["versions"][0]["changes"], [])
        self.assertEqual(self._post(rc.id, {"action": "restore", "version": 9}, USERS[2]["id"]).status_code, 409)
        r = self._post(rc.id, {"action": "clear_versions"}, USERS[0]["id"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["versions"], [])


class TestPublishedVersionsReview(TestPublishedVersions.__bases__[0]):
    """Review follow-ups (2026-12-12)."""

    def _pub(self, rc):
        return _svc().publish(rc, True, "Admin", actor_id=1)

    async def test_lineup_only_change_is_a_change_and_restorable(self):
        db.update_chat_settings(CHAT_ID, sport="football")
        rc = await self._game_with(10)
        _svc().form(rc, 2, "Admin", actor_id=1, rng=random.Random(1))
        self._pub(self._rc())
        from services import lineup
        lineup.clear(self._rc(), "Prankster")               # nobody changes team
        ch = _svc().versions(self._rc())[0]["changes"]
        self.assertTrue(any("moved on the pitch" in c for c in ch), ch)
        v, text = self._pub(self._rc())
        self.assertNotIn("no changes", text)
        _svc().restore(self._rc(), 1, "Admin", actor_id=1)
        self.assertEqual(_svc().versions(self._rc())[1]["changes"], [], "v1 is now the sheet again")

    async def test_preview_matches_what_restore_does(self):
        rc = await self._game_with(6)
        _svc().form(rc, 2, "Admin", actor_id=1, rng=random.Random(3))
        self._pub(self._rc())
        await self.vote_out(USERS[0])
        await self.vote_in(USERS[6])
        _svc().reshuffle(self._rc(), "User3", actor_id=USERS[2]["id"], rng=random.Random(4))
        ch = _svc().versions(self._rc())[0]["changes"]
        self.assertFalse(any(USERS[0]["first_name"] in c for c in ch), f"someone gone isn't coming back: {ch}")
        _svc().restore(self._rc(), 1, "Admin", actor_id=1)
        self.assertEqual(_svc().versions(self._rc())[0]["changes"], [], "after the restore: same as now")

    async def test_team_log_is_not_the_admin_audit_log_and_is_pruned(self):
        rc = await self._game_with(4)
        _svc().form(rc, 2, "Admin", actor_id=1)
        _svc().reshuffle(self._rc(), "User1", actor_id=USERS[0]["id"])
        audit = [r.get("action_type") for r in db.get_admin_audit_log(CHAT_ID, limit=100)]
        self.assertNotIn("teams", audit)
        self.assertEqual(db.count_admin_audit_log(CHAT_ID), len(audit))
        with db._cursor(commit=True) as c:
            c.execute(f"UPDATE admin_actions SET created_at = {db.ph()} WHERE action_type = 'teams'",
                      ("2020-01-01 00:00:00",))
        self.assertGreaterEqual(db.prune_vote_log(90), 2)
        with db._cursor() as c:
            c.execute("SELECT COUNT(*) AS n FROM admin_actions WHERE action_type = 'teams'")
            self.assertEqual(int(c.fetchone()["n"]), 0)

    async def test_account_merge_rekeys_saved_versions(self):
        rc = await self._game_with(4)
        _svc().form(rc, 2, "Admin", actor_id=1)
        self._pub(self._rc())
        old, new = USERS[0]["id"], 987654321
        from services import account_merge
        with db._cursor(commit=True) as c:
            account_merge._merge_rows(c, old, new)
        sheet = db.list_team_versions(self._rc().id)[0]["sheet"]
        keys = {r["who_key"] for r in sheet}
        self.assertIn(f"u{new}", keys)
        self.assertNotIn(f"u{old}", keys)

    async def test_locked_teams_still_show_versions_in_telegram(self):
        rc = await self._game_with(4)
        tg = TestTelegramSheet
        await tg._tap(self, f"tm:form:{rc.id}:2", USERS[0])
        await tg._tap(self, f"tm:pub:{rc.id}", USERS[0])
        await tg._tap(self, f"tm:lock:{rc.id}", USERS[0])
        self.assertEqual(tg._buttons(self)["🕘 Versions (1)"], f"tm:vers:{rc.id}")
        await tg._tap(self, f"tm:vers:{rc.id}", USERS[0])
        self.assertIn("Unlock the teams to restore", tg._edited_text(self))
        self.assertFalse(any(k.startswith("↩ Restore") for k in tg._buttons(self)))
        self.assertIn("🗑 Clear versions (admin)", tg._buttons(self))
