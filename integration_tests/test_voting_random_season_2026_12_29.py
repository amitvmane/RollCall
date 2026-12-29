"""Seasons of random votes through every door — typed commands, panel taps,
the web page (member, guest, admin), limits, removals, moves, restarts, two
open games at once — each step checked against a plain model of the rules
(owner, 2026-12-29: "test all scenarios of voting"):

  * IN / OUT / MAYBE / WAITING are exactly who the model says, in order;
  * memory, a fresh read of the database and the web page's reply agree;
  * nobody waits while a spot is free, nobody is on two lists;
  * the tapped or typed command is always answered;
  * the group is told WAITING, never IN, for someone who is waiting;
  * a closed game's panel never shows another game's list.

VOTE_SEEDS=200 for a long run."""
import os
import random
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import data_audit
import db
from helpers import ADMIN_USER, CHAT_ID, USERS, IntegrationBase
from mock_helpers import get_mock_bot
from models import RollCall
from services import guest_ids
from test_guest_ids import _all as _ids

SEEDS = range(int(os.environ.get("VOTE_SEEDS", "4")))
BOT_TOKEN = "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"
GUESTS = ("Raju", "Tariq", "Mohan")
LISTS = ("in", "out", "maybe", "wait")


class Model:
    """The rules, written again without looking at the code under test."""

    def __init__(self):
        self.lists = {k: [] for k in LISTS}
        self.notes = {}
        self.limit = None

    def where(self, who):
        return next((k for k in LISTS if who in self.lists[k]), None)

    def _fill(self):
        while self.lists["wait"] and (self.limit is None or len(self.lists["in"]) < self.limit):
            self.lists["in"].append(self.lists["wait"].pop(0))

    def vote(self, who, to, note):
        """note None = a tap: a note already there stays."""
        at = self.where(who)
        if at == to or (to == "in" and at == "wait"):
            if note is not None:
                self.notes[who] = note
            return
        self.notes[who] = note or ""
        if at:
            self.lists[at].remove(who)
        full = self.limit is not None and len(self.lists["in"]) >= self.limit
        self.lists["wait" if to == "in" and full else to].append(who)
        self._fill()

    def move(self, who, to):
        """An admin's move: refused (nothing changes) onto a full IN list."""
        if self.where(who) in (None, to):
            return
        if to == "in" and self.limit is not None and len(self.lists["in"]) >= self.limit:
            return
        self.vote(who, to, self.notes.get(who)) if self.where(who) != "wait" or to != "in" else self._up(who)

    def _up(self, who):
        self.lists["wait"].remove(who)
        self.lists["in"].append(who)

    def remove(self, who):
        at = self.where(who)
        if at:
            self.lists[at].remove(who)
            self.notes.pop(who, None)
            self._fill()

    def set_limit(self, n):
        self.limit = n or None
        if n and len(self.lists["in"]) > n:
            self.lists["wait"] = self.lists["in"][n:] + self.lists["wait"]
            self.lists["in"] = self.lists["in"][:n]
        self._fill()


def _who(uid):
    """A guest is one person in any capitals; the first spelling typed is kept."""
    return uid.title() if isinstance(uid, str) else uid


def _of(rc):
    return {"in": rc.inList, "out": rc.outList, "maybe": rc.maybeList, "wait": rc.waitList}


class TestRandomVotingSeason(IntegrationBase):

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": BOT_TOKEN}))
        for call in ("edit_message_text", "edit_message_reply_markup", "answer_callback_query"):
            self.enterContext(patch.object(get_mock_bot(), call, AsyncMock()))   # another test may leave one broken
        from api.identity import issue_identity_token
        from api.main import app
        self.http = TestClient(app)
        self.token_of = issue_identity_token
        self.group = db.get_or_create_chat(CHAT_ID)["group_web_token"]
        db.set_web_admin(CHAT_ID, ADMIN_USER["id"], "Admin")
        db.set_web_admin_role(CHAT_ID, ADMIN_USER["id"], "owner")

    def _web(self, path, **body):
        from api.rate_limit import reset_buckets_for_tests
        reset_buckets_for_tests()
        r = self.http.post(f"/api/v1/web/{path}", json=body)
        self.assertLess(r.status_code, 500, (self.step, r.text))
        return r

    def _check(self, games):
        rcs = self.mgr.get_rollcalls(CHAT_ID)
        self.assertEqual([rc.id for rc in rcs], [g for g, _ in games], self.step)
        web = self.http.get(f"/api/v1/web/group/{self.group}").json()["rollcalls"]
        for n, (rc, (_, model), page) in enumerate(zip(rcs, games, web), 1):
            stored = RollCall("", db_id=rc.id)
            for k in LISTS:
                want = [(w, model.notes.get(w, "")) for w in model.lists[k]]
                self.assertEqual([(_who(u.user_id), u.comment or "") for u in _of(rc)[k]], want, (self.step, k))
                self.assertEqual([(_who(u.user_id), u.comment or "") for u in _of(stored)[k]], want,
                                 (self.step, k, "after a restart"))
                self.assertEqual([u.name for u in _of(stored)[k]], [u.name for u in _of(rc)[k]], (self.step, k))
                self.assertEqual([(_who(u["user_id"] or u["name"]), u["comment"]) for u in
                                  page["waiting" if k == "wait" else k]], want, (self.step, k, "web"))
            everyone = [u.user_id for k in LISTS for u in _of(rc)[k]]
            self.assertEqual(len(everyone), len(set(everyone)), self.step)
            self.assertEqual(sorted(map(str, everyone)), sorted(str(u.user_id) for u in rc.allNames), self.step)
            self.assertFalse(rc.waitList and (rc.inListLimit is None or len(rc.inList) < rc.inListLimit), self.step)
            self.assertEqual(self.bs._panel_msg_ids.get((CHAT_ID, n)), self.panel_of[rc.id], (self.step, "panel"))
        before = _ids()                          # filed as it happened: working it all out again changes nothing
        guest_ids.build(CHAT_ID)
        self.assertEqual(_ids(), before, self.step)
        for args, kw in get_mock_bot().edit_message_text.call_args_list:
            for closed, others in self.closed_panels.items():
                if args[2] == closed:
                    self.assertFalse([t for t in others if f"Title: {t}\n" in str(args[0])],
                                     (self.step, "another game drawn on a closed panel"))

    def _said(self, who, model):
        """Whoever is waiting was not announced as IN."""
        if model.where(who) == "wait":
            name = who if isinstance(who, str) else f"User{who}"
            for t in self.sent_texts():
                self.assertNotIn(f"{name} → IN", t, self.step)

    async def season(self, seed):
        rnd = random.Random(seed)
        games, self.panel_of, self.closed_panels, titles, done = [], {}, {}, {}, set()
        bot = get_mock_bot()

        async def start():
            title = f"S{seed}G{len(titles)}"
            await self.start_roll_call(self.msg(f"/src {title}"))
            rc = self.mgr.get_rollcalls(CHAT_ID)[-1]
            titles[rc.id] = title
            self.panel_of[rc.id] = rc.panel_msg_id
            games.append((rc.id, Model()))

        await start()
        for i in range(90):
            for m in (bot.send_message, bot.edit_message_text, bot.answer_callback_query):
                m.reset_mock()
            self.bs._rate_limits.clear()
            n = rnd.randrange(len(games)) if games else 0
            act = rnd.choice(("typed", "typed", "tap", "tap", "web", "web", "guest", "guest", "web_guest",
                              "web_admin_guest", "limit", "move", "remove", "start", "end", "restart"))
            if not games:
                act = "start"
            self.step = f"seed {seed} step {i} {act}"
            done.add(act)
            u, g, to = rnd.choice(USERS[:7]), rnd.choice(GUESTS), rnd.choice(("in", "in", "out", "maybe"))
            note = rnd.choice(("", "", "late", "bringing a ball"))
            rid, model = games[n] if games else (None, None)
            who = None
            if act == "start":
                if len(games) < 3:
                    await start()
            elif act == "typed":
                f = {"in": self.in_user, "out": self.out_user, "maybe": self.maybe_user}[to]
                await f(self.msg(f"/{to} {note} ::{n + 1}", u))
                who = u["id"]
                model.vote(who, to, note)
                self.assertTrue(self.sent_texts(), self.step)
            elif act == "tap":
                await self.callback_handler(self.call(f"btn_{to}_{n + 1}_{rid}", u, message_id=self.panel_of[rid]))
                who = u["id"]
                model.vote(who, to, None)
                self.assertEqual(bot.answer_callback_query.call_count, 1, self.step)
            elif act == "web":
                rc = self.mgr.get_rollcall(CHAT_ID, n)
                self._web(f"{rc.web_token}/vote", name="x", vote=to, id_token=self.token_of(u["id"]), comment=note)
                who = u["id"]
                model.vote(who, to, note or None)
            elif act in ("guest", "web_guest", "web_admin_guest"):
                who = g
                at = model.where(g)
                if act == "guest":
                    f = {"in": self.set_in_for, "out": self.set_out_for, "maybe": self.set_maybe_for}[to]
                    await f(self.msg(f"/{'s' + to[0] + 'f'} {rnd.choice((g, g.lower()))} {note} ::{n + 1}"))
                    self.assertTrue(self.sent_texts(), self.step)
                elif act == "web_guest":
                    rc = self.mgr.get_rollcall(CHAT_ID, n)
                    self._web(f"{rc.web_token}/vote", name=g, vote=to, comment=note)
                else:
                    self._web(f"group/{self.group}/proxy-vote", id_token=self.token_of(ADMIN_USER["id"]),
                              rollcall_num=n + 1, rollcall_id=rid, proxy_name=g, vote=to, comment=note)
                if not (to == "in" and at in ("in", "wait")):       # already there: refused, note and all
                    model.vote(g, to, note)
            elif act == "limit":
                cap = rnd.choice((0, 1, 2, 3, 5))
                await self.wait_limit(self.msg(f"/set_limit {cap} ::{n + 1}"))
                model.set_limit(cap)
            elif act in ("move", "remove"):
                people = [w for k in LISTS for w in model.lists[k]]
                if people:
                    who = rnd.choice(people)
                    body = dict(id_token=self.token_of(ADMIN_USER["id"]), rollcall_num=n + 1, rollcall_id=rid,
                                name=who if isinstance(who, str) else f"User{who}",
                                user_id=who if isinstance(who, int) else None, is_proxy=isinstance(who, str))
                    if act == "remove":
                        self._web(f"group/{self.group}/rollcalls/remove-user", **body)
                        model.remove(who)
                    else:
                        self._web(f"group/{self.group}/rollcalls/move-user", new_status=to, **body)
                        model.move(who, to)
            elif act == "restart":
                self.mgr.clear_cache()
                self.bs._panel_msg_ids.clear()
                for k, rc in enumerate(self.mgr.get_rollcalls(CHAT_ID), 1):
                    self.bs._panel_msg_ids[(CHAT_ID, k)] = rc.panel_msg_id
            elif act == "end":
                how = rnd.choice(("erc", "xrc", "web_end", "web_cancel", "tap"))
                if how == "erc":
                    await self.end_roll_call(self.msg(f"/erc played ::{n + 1}"))
                elif how == "xrc":
                    await self.cancel_roll_call(self.msg(f"/xrc rain ::{n + 1}"))
                elif how == "tap":
                    await self.callback_handler(self.call(f"btn_endconfirm_{n + 1}_{rid}",
                                                          message_id=self.panel_of[rid]))
                else:
                    self._web(f"group/{self.group}/{'end' if how == 'web_end' else 'cancel'}-rollcall",
                              id_token=self.token_of(ADMIN_USER["id"]), rollcall_num=n + 1, rollcall_id=rid)
                self.step += " " + how
                games.pop(n)
                self.closed_panels[self.panel_of[rid]] = [t for r, t in titles.items() if r != rid]
            if who is not None and model.where(who):
                self._said(who, model)
            self._check(games)
        self.assertEqual([p for found in data_audit.run_chat(CHAT_ID).values() for p in found], [], seed)
        while games:
            await self.end_roll_call(self.msg("/erc played ::1"))
            games.pop(0)
        return done

    async def test_random_seasons(self):
        db.update_chat_settings(CHAT_ID, ghost_tracking_enabled=False)
        self.mgr.clear_cache()
        done = set()
        for seed in SEEDS:
            with self.subTest(seed=seed):
                self.mgr.clear_cache()
                for rc in list(self.mgr.get_rollcalls(CHAT_ID)):
                    self.mgr.remove_rollcall(CHAT_ID, 0)
                self.bs._panel_msg_ids.clear()
                done |= await self.season(seed)
        self.assertGreaterEqual(len(done), 12)
