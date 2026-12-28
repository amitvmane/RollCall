"""
/sif @username — no ping on every update.

The entry was stored as the text "@ravi", so each announcement and panel
redraw printed "@ravi" and Telegram turned it into a mention: the member was
pinged every time anything changed. Now:
  - @username of a current member → that MEMBER's own vote, under their name
    (and they can't appear twice once they vote themselves);
  - an @name the bot doesn't know → a guest named without the "@".
"""
import db
from helpers import IntegrationBase, ADMIN_USER, CHAT_ID, USERS

A, B = USERS[0], USERS[1]


class TestSifAtUsername(IntegrationBase):

    def _rc(self):
        return self.mgr.get_rollcall(CHAT_ID, 0)

    async def _known(self, user):
        db.upsert_chat_member(CHAT_ID, user["id"], user["first_name"], user["username"])

    async def test_known_member_is_recorded_as_themselves_and_never_tagged(self):
        await self.start_rc("Sunday")
        await self._known(A)
        await self.set_in_for(self.msg(f"/sif @{A['username']}", ADMIN_USER))
        ins = self._rc().inList
        self.assertEqual([(u.user_id, u.name) for u in ins], [(A["id"], A["first_name"])])
        said = "\n".join(self.sent_texts())
        self.assertIn(f"{A['first_name']} → IN for 'Sunday'", said)
        self.assertNotIn(f"@{A['username']}", said)

    async def test_case_does_not_matter(self):
        await self.start_rc("Sunday")
        await self._known(A)
        await self.set_in_for(self.msg(f"/sif @{A['username'].upper()}", ADMIN_USER))
        self.assertEqual([u.user_id for u in self._rc().inList], [A["id"]])

    async def test_their_own_vote_later_is_the_same_entry(self):
        await self.start_rc("Sunday")
        await self._known(A)
        await self.set_in_for(self.msg(f"/sif @{A['username']}", ADMIN_USER))
        await self.vote_out(A)
        rc = self._rc()
        self.assertEqual(rc.inList, [])
        self.assertEqual([u.user_id for u in rc.outList], [A["id"]], "one entry, not a guest + the member")

    async def test_sof_and_smf_for_a_member(self):
        await self.start_rc("Sunday")
        await self._known(A)
        await self._known(B)
        await self.set_out_for(self.msg(f"/sof @{A['username']}", ADMIN_USER))
        await self.set_maybe_for(self.msg(f"/smf @{B['username']}", ADMIN_USER))
        rc = self._rc()
        self.assertEqual([u.user_id for u in rc.outList], [A["id"]])
        self.assertEqual([u.user_id for u in rc.maybeList], [B["id"]])
        self.assertNotIn("@", "\n".join(t for t in self.sent_texts() if "→" in t))

    async def test_an_unknown_handle_is_a_guest_without_the_at(self):
        await self.start_rc("Sunday")
        await self.set_in_for(self.msg("/sif @stranger_x", ADMIN_USER))
        ins = self._rc().inList
        self.assertEqual([(u.user_id, u.name) for u in ins], [("stranger_x", "stranger_x")])
        self.assertNotIn("@stranger_x", "\n".join(self.sent_texts()))

    async def test_a_plain_name_is_unchanged(self):
        await self.start_rc("Sunday")
        await self._known(A)
        await self.set_in_for(self.msg(f"/sif {A['first_name']}", ADMIN_USER))
        self.assertEqual(self._rc().inList, [], "never the member by spelling alone, and never a guess")
        self.assertIn(f"There is a member called {A['first_name']}.", self.sent_texts()[-1])

    async def test_sof_counts_one_vote_not_two(self):
        from services import app_usage
        await self.start_rc("Sunday")
        app_usage.reset_for_tests()
        await self.set_out_for(self.msg("/sof Raju", ADMIN_USER))
        with app_usage._lock:
            votes = sum(v[1] for k, v in app_usage._pending.items() if k[0] == CHAT_ID)
        self.assertEqual(votes, 1)


class TestAnonymousGuestCantImpersonate(IntegrationBase):
    """Review 2026-12-14: the group link's guest vote (no sign-in) goes through
    the same proxy service. Typing "@user1" as the name must not cast
    member User1's vote — only an admin's /sif may stand in for a member."""

    async def test_guest_vote_named_after_a_member_handle_is_refused(self):
        from exceptions import incorrectParameter
        from services import web as web_svc
        await self.start_rc("Sunday")
        db.upsert_chat_member(CHAT_ID, A["id"], A["first_name"], A["username"])
        rc = self.mgr.get_rollcall(CHAT_ID, 0)
        with self.assertRaises(incorrectParameter):
            await web_svc.vote_by_token(rc.web_token, f"@{A['username']}", "in")
        self.assertEqual(self.mgr.get_rollcall(CHAT_ID, 0).inList, [])

    async def test_the_service_never_stands_in_for_a_member_unless_asked(self):
        """Defence in depth: any caller that isn't an admin path (no
        allow_member) gets a guest, never the member's vote."""
        from services import proxy as proxy_svc
        await self.start_rc("Sunday")
        db.upsert_chat_member(CHAT_ID, A["id"], A["first_name"], A["username"])
        await proxy_svc.set_in_for(CHAT_ID, 0, "web", f"@{A['username']}")
        ins = self.mgr.get_rollcall(CHAT_ID, 0).inList
        self.assertEqual([u.user_id for u in ins], [A["username"]])
