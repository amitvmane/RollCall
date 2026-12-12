"""
One details block for a rollcall wherever it's shown in full (2026-11-30):
the panel, /erc's summary, team sheets, the lineup, publish and reminders
all carry the same lines from services.common.rollcall_details — title, ID,
when, where, fee, IN/limit — only the ones that are set.
"""
import random
from datetime import datetime, timedelta

import db
from helpers import IntegrationBase, USERS, CHAT_ID


class TestOneDetailsBlock(IntegrationBase):

    async def _game(self):
        db.get_or_create_chat(CHAT_ID)
        db.update_chat_settings(CHAT_ID, teams_enabled=1, sport="football")
        await self.start_rc("Sunday Game")
        for u in USERS[:8]:
            await self.vote_in(u)
        rc = self.rc()
        rc.location = "Turf 3, Whitefield"
        rc.event_fee = "800"
        rc.inListLimit = 10
        rc.finalizeDate = (datetime.now() + timedelta(days=1)).replace(hour=19, minute=0, second=0, microsecond=0)
        rc.save()
        from services import teams
        teams.form(self.rc(), 2, "Admin", actor_id=1, rng=random.Random(1))
        return self.rc()

    async def test_every_full_view_carries_the_same_details(self):
        rc = await self._game()
        from services.common import rollcall_details_text
        block = rollcall_details_text(rc)
        for want in ("🗓 ", "📍 Turf 3, Whitefield", "💰 Fee 800", "👥 8/10 IN"):
            self.assertIn(want, block)

        from handlers.lifecycle import _build_panel_text
        from services import lineup, teams
        from check_reminders import _reminder_text
        views = {
            "panel": _build_panel_text(rc, 1),
            "erc summary": rc.finishList().replace("__RCID__", "1"),
            "team sheet": teams.render_text(rc, teams.view(rc)),
            "lineup": lineup.render_text(rc, lineup.view(rc)),
            "reminder": _reminder_text(rc, 1, 2),
        }
        db.update_chat_settings(CHAT_ID, sport=None)
        views["plain team publish"] = teams.publish(rc, True, "Admin", actor_id=1)[1]
        for name, text in views.items():
            self.assertIn(block, text, f"{name} is missing the details")
            self.assertTrue("ID: 1" in text, f"{name} doesn't name the rollcall's ID")
        self.assertIn("💰 Per head: 100", views["erc summary"])

    async def test_unset_details_are_left_out(self):
        await self.start_rc("Casual")
        await self.vote_in(USERS[0])
        text = self.rc().allList()
        self.assertNotIn("📍", text)
        self.assertNotIn("💰", text)
        self.assertNotIn("Yet to decide", text)
        self.assertIn("👥 1 IN", text)


class TestTeamCounts(TestOneDetailsBlock):

    async def test_lineup_teams_say_how_many_and_open_spots(self):
        rc = await self._game()                       # 8 IN, 2 teams → 4-a-side, all placed
        from services import lineup
        text = lineup.render_text(rc, lineup.view(rc))
        self.assertIn("Team A · 4 players (", text)
        self.assertIn("Team B · 4 players (", text)
        lineup.set_side(self.rc(), 5, "Admin")        # 5-a-side: one spot open on each team
        text = lineup.render_text(self.rc(), lineup.view(self.rc()))
        self.assertIn("4 players, 1 spot open", text)

    async def test_plain_sheet_numbers_restart_per_team(self):
        rc = await self._game()
        db.update_chat_settings(CHAT_ID, sport=None)
        from services import teams
        text = teams.render_text(rc, teams.view(rc))
        self.assertIn("🔴 Team A · 4 players\n1. ", text)
        self.assertIn("🔵 Team B · 4 players\n1. ", text)
        self.assertIn("\n4. ", text)
