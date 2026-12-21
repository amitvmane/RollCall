"""A burst of review taps draws the keyboard a couple of times, not per tap.

Telegram allows ~20 edits a minute in a group. The late/no-show review used
to redraw its whole keyboard on every tap, so a quick run of taps hit 429
and the pacing replayed every intermediate keyboard in order — slower the
faster the admin tapped. Taps now answer at once (the toast is the feedback)
and redraw through chat_outbox.coalesce; the last draw shows the last state.
"""
import asyncio
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "rollCall"))

CID, RC = -100, 42
PLAYERS = [{"user_id": i, "first_name": f"P{i}", "proxy_name": None} for i in range(1, 11)]


def _call(data, mid=777):
    call = MagicMock()
    call.data = data
    call.id = f"cb-{data}"
    call.from_user.id = 1
    call.message.chat.id = CID
    call.message.message_id = mid
    return call


class TestReviewTapsCoalesced(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        import chat_outbox
        import handlers.ghost as g
        self.g = g
        self.row = {"id": RC, "absent_marked": False, "is_cancelled": False}
        self.drawn = []          # the selection each drawn keyboard showed
        self.late = set()

        async def slow_edit(cid, mid, reply_markup=None):
            await asyncio.sleep(0.05)        # a real edit takes a round trip
            self.drawn.append(reply_markup)

        def build(rc, in_users, selected, out_users=None, show_out=False):
            return frozenset(selected)

        late_svc = MagicMock()
        late_svc.late_keys = lambda rc: set(self.late)
        late_svc.who_key = lambda uid, pname: f"u{uid}" if uid else f"p{pname}"

        def set_late(cid, rc, user_id=None, proxy_name=None, late=False, marked_by=None):
            k = late_svc.who_key(user_id, proxy_name)
            (self.late.add if late else self.late.discard)(k)
        late_svc.set_late = set_late

        g._ghost_selections.pop((CID, RC), None)
        g._live_pickers.clear()
        self.patches = [
            patch.object(chat_outbox, "PANEL_SETTLE", 0.1),
            patch.object(g, "is_chat_admin", new=AsyncMock(return_value=True)),
            patch.object(g, "bot"),
            patch.object(g, "get_rollcall_in_chat", side_effect=lambda rc, cid: self.row),
            patch.object(g, "get_rollcall_in_users", return_value=PLAYERS),
            patch.object(g, "get_rollcall_out_users", return_value=[]),
            patch.object(g, "load_ghost_selections", return_value=set()),
            patch.object(g, "save_ghost_selections"),
            patch.object(g, "track_review"),
            patch.object(g, "safe_edit_markup", new=slow_edit),
            patch.object(g, "_build_ghost_select_keyboard", new=build),
            patch.object(g.ghost_svc, "recorded", return_value=set()),
            patch.dict(sys.modules, {"services.late_arrivals": late_svc}),
        ]
        for p in self.patches:
            p.start()
        g.bot.answer_callback_query = AsyncMock()
        import services
        self._old_late = getattr(services, "late_arrivals", None)
        services.late_arrivals = late_svc

    async def asyncTearDown(self):
        import services
        for p in reversed(self.patches):
            p.stop()
        if self._old_late is not None:
            services.late_arrivals = self._old_late
        self.g._ghost_selections.pop((CID, RC), None)
        self.g._live_pickers.clear()

    async def _settle(self):
        await asyncio.sleep(0.5)

    async def test_ten_taps_draw_far_fewer_times_and_end_on_the_final_state(self):
        taps = [self.g.ghost_callback_handler(_call(f"ghost_tog_{RC}_{p['user_id']}"))
                for p in PLAYERS]
        await asyncio.gather(*taps)
        await self._settle()
        self.assertLessEqual(len(self.drawn), 3, f"{len(self.drawn)} edits for 10 taps")
        self.assertEqual(self.drawn[-1], frozenset(range(1, 11)))
        # Every tap was answered at once, with a toast naming the player.
        self.assertEqual(self.g.bot.answer_callback_query.await_count, 10)
        toasts = [c.args[1] for c in self.g.bot.answer_callback_query.await_args_list]
        self.assertIn("👻 P3 — no-show", toasts)

    async def test_late_and_no_show_still_exclude_each_other(self):
        await self.g.ghost_callback_handler(_call(f"ghost_tog_{RC}_3"))
        await self.g.ghost_callback_handler(_call(f"ghost_late_{RC}_3"))
        await self._settle()
        self.assertEqual(self.drawn[-1], frozenset())
        self.assertEqual(self.late, {"u3"})
        await self.g.ghost_callback_handler(_call(f"ghost_tog_{RC}_3"))
        await self._settle()
        self.assertEqual(self.drawn[-1], frozenset({3}))
        self.assertEqual(self.late, set())

    async def test_no_redraw_lands_after_the_review_is_done(self):
        """A trailing redraw must never put the grid back over the summary."""
        taps = [self.g.ghost_callback_handler(_call(f"ghost_tog_{RC}_{i}")) for i in (1, 2, 3)]
        await asyncio.gather(*taps)
        n = len(self.drawn)
        self.g._picker_closed(CID, 777)            # what Done does first
        self.row["absent_marked"] = True
        await self._settle()
        self.assertEqual(len(self.drawn), n)

    async def test_a_tap_in_flight_never_reopens_a_closed_picker(self):
        """Pre-deploy review: a ⏰ tap mid-await when Done ran re-opened the
        picker and drew its buttons back under the summary. Done leaves a
        tombstone; a tap's redraw (force=False) respects it."""
        self.g._picker_open(CID, 777, "review")
        self.g._picker_closed(CID, 777)                       # Done
        self.g._picker_open(CID, 777, "review", force=False)  # the late tap
        self.assertEqual(self.g._live_pickers[(CID, 777)], "closed")
        await self.g._redraw_picker(CID, RC, 777, "review", PLAYERS, [])
        await self._settle()
        self.assertEqual(self.drawn, [])
        # An explicit open (✏️ Fix late marks) still opens it.
        self.g._picker_open(CID, 777, "fix")
        self.assertEqual(self.g._live_pickers[(CID, 777)], "fix")

    async def test_a_forged_player_id_is_refused(self):
        """Callback data is forgeable: 👻 on someone not on this game is refused
        (pre-deploy review; guests were already checked)."""
        await self.g.ghost_callback_handler(_call(f"ghost_tog_{RC}_999"))
        await self._settle()
        self.assertNotIn(999, self.g._ghost_selections.get((CID, RC), set()))
        self.assertEqual(self.drawn, [])


if __name__ == "__main__":
    unittest.main()
