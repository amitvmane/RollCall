"""Your own vote is echoed to the group by name, never as an @tag — a tag
pinged the voter on every vote. Tags stay where someone must hear the news:
moved off the waiting list."""
from unittest.mock import patch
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


class TestNamesakeLabelNoTag(IntegrationBase):

    async def test_member_and_same_named_guest_listed_without_a_tag(self):
        await self.start_rc("Sunday")
        await self.vote_in(A)
        with patch("services.proxy._check_guest_name"):    # as older builds filed it
            await self.set_in_for(self.msg(f"/sif {A['first_name']}", ADMIN_USER))
        from rollcall_manager import manager
        from helpers import CHAT_ID
        rc = manager.get_rollcall(CHAT_ID, 0)
        names = sorted(u.name for u in rc.inList)
        self.assertEqual(names, sorted([f"{A['first_name']} ({A['username']})", A["first_name"]]))
        self.assertFalse(any("@" + A["username"] in t for t in self.sent_texts()), self.sent_texts())


class TestBuzzLongLists(IntegrationBase):

    def test_mentions_are_chunked_under_telegrams_limit(self):
        from handlers.lists import _mention_chunks
        people = [{"user_id": 10_000 + i, "first_name": f"Player number {i}", "username": None}
                  for i in range(200)]
        chunks = _mention_chunks(people)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 3000 for c in chunks))
        joined = " ".join(chunks)
        for p in people:
            self.assertIn(f"tg://user?id={p['user_id']})", joined)
        self.assertEqual(_mention_chunks([]), [""])
