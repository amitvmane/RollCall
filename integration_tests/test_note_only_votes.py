"""
A vote that only changes the note (already in that list) is reported as
note_only, so every surface announces "still IN — note: …" instead of a
fresh "→ IN". A panel tap (no note sent) keeps the existing note instead of
wiping it (2026-12-09 review).
"""
from helpers import IntegrationBase, CHAT_ID

import db  # noqa: F401  (IntegrationBase sets up the database)

MEMBER = 4242


class TestNoteOnlyVotes(IntegrationBase):

    async def test_web_member_note_change_is_note_only(self):
        from services.web import vote_by_token, _ensure_web_token
        rc = await self.start_rc("Friday Football")
        tok = _ensure_web_token(rc)
        first = await vote_by_token(tok, "Asha", "in", tg_user_id=MEMBER)
        self.assertTrue(first["changed"])
        self.assertFalse(first["note_only"])
        second = await vote_by_token(tok, "Asha", "in", tg_user_id=MEMBER, comment="10 min late")
        self.assertTrue(second["changed"])
        self.assertTrue(second["note_only"])

    async def test_vote_without_a_note_keeps_the_note(self):
        from services import voting
        from exceptions import alreadyInList
        rc = await self.start_rc("Friday Football")
        await voting.vote_in(CHAT_ID, MEMBER, "Asha", None, "running late")
        with self.assertRaises(alreadyInList):          # a tap: same status, no note sent
            await voting.vote_in(CHAT_ID, MEMBER, "Asha", None, None)
        me = next(u for u in rc.inList if u.user_id == MEMBER)
        self.assertEqual(me.comment, "running late")
        res = await voting.vote_in(CHAT_ID, MEMBER, "Asha", None, "")   # typed /in: clears it
        self.assertTrue(res["note_only"])
        self.assertEqual(next(u for u in rc.inList if u.user_id == MEMBER).comment, "")

    async def test_status_change_is_not_note_only(self):
        from services import voting
        await self.start_rc("Friday Football")
        await voting.vote_in(CHAT_ID, MEMBER, "Asha", None, "late")
        res = await voting.vote_out(CHAT_ID, MEMBER, "Asha", None, None)
        self.assertFalse(res["note_only"])
        self.assertEqual(res["user"]["comment"], "")     # a tap to OUT doesn't carry the IN note
