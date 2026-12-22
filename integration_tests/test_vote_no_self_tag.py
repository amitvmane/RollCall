"""Your own vote is echoed to the group by name, never as an @tag — a tag
pinged the voter on every vote. Tags stay where someone must hear the news:
moved off the waiting list."""
from helpers import IntegrationBase, ADMIN_USER, USERS

A, B = USERS[0], USERS[1]


class TestVoteEchoNoTag(IntegrationBase):

    async def test_own_votes_are_named_not_tagged(self):
        await self.start_rc("Sunday")
        await self.vote_in(A)
        await self.vote_out(B)
        echoes = [t for t in self.sent_texts() if "→ IN" in t or "→ OUT" in t or " IN for" in t or "OUT" in t]
        self.assertTrue(any(A["first_name"] in t for t in echoes), echoes)
        self.assertFalse(any("@" + A["username"] in t or "@" + B["username"] in t for t in self.sent_texts()),
                         self.sent_texts())

    async def test_promotion_off_the_waiting_list_still_tags(self):
        await self.start_rc("Sunday")
        await self.wait_limit(self.msg("/set_limit 1", ADMIN_USER))
        await self.vote_in(A)
        await self.vote_in(B)                       # waiting
        self.assertFalse(any("@" + B["username"] in t for t in self.sent_texts()))
        await self.vote_out(A)                      # B moves up: they must hear it
        self.assertTrue(any("@" + B["username"] in t for t in self.sent_texts()), self.sent_texts())
