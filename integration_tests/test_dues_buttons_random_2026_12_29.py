"""Seasons of random taps on the dues buttons the bot itself drew — /dues, the
settled game's post, reminders — by admins and members, on fresh and old
messages, with the web page's own calls in between (owner, 2026-12-29: "test all
scenarios of … due system in detail"). After every step the books are right
(test_dues_random_season), every tap was answered, nothing crashed, and no
button is over Telegram's 64 bytes. DUES_TAP_SEEDS=100 for a long run."""
import logging
import os
import random
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import db
import live_sync
import test_dues_random_season_2026_12_27 as books
from helpers import ADMIN_USER, CHAT_ID, USERS, make_call
from mock_helpers import _next_msg_id, get_mock_bot
from services import dues as dues_svc
from test_dues_one_message_2026_12_27 import _rows

SEEDS = range(int(os.environ.get("DUES_TAP_SEEDS", "4")))
BOT_TOKEN = "123456789:TEST_BOT_TOKEN_FOR_UNIT_TESTS_ONLY"
PLAYERS, GUESTS = USERS[:6], ("Raju", "Mohan", "Tariq")


class _Crashes(logging.Handler):
    def __init__(self):
        super().__init__(logging.ERROR)
        self.seen = []

    def emit(self, record):
        self.seen.append(self.format(record))


class TestRandomTaps(books.TestRandomSeason):

    test_random_seasons = None                      # the parent's own test

    def setUp(self):
        super().setUp()
        from api.main import app
        self.http = TestClient(app)
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_TOKEN": BOT_TOKEN}))
        self.gt = db.get_or_create_chat(CHAT_ID)["group_web_token"]
        self.screens = {}                           # message id → its buttons
        self.dm_paid = 0
        self.where = {}                             # message id → the chat it is in
        bot = get_mock_bot()

        def keep(mid, kb):
            self.screens.pop(mid, None)
            buttons = [b for r in _rows(kb) for b in r if b.callback_data] if kb is not None else []
            for b in buttons:
                self.assertLessEqual(len(b.callback_data.encode()), 64, b.callback_data)
                self.assertLessEqual(len(b.text), 64, b.text)
            if buttons:
                self.screens[mid] = (kb, buttons)

        def send(*a, reply_markup=None, **k):
            m = type("Sent", (), {"message_id": _next_msg_id()})()
            keep(m.message_id, reply_markup)
            self.where[m.message_id] = a[0] if a else k.get("chat_id")
            return m

        def edit(text, cid=None, mid=None, reply_markup=None, **k):
            self.assertLessEqual(len(text), 4096)
            keep(k.get("message_id", mid), reply_markup)

        def edit_kb(*a, reply_markup=None, **k):
            keep(k.get("message_id", a[1] if len(a) > 1 else None), reply_markup)
        for name, fn in (("send_message", send), ("edit_message_text", edit), ("edit_message_reply_markup", edit_kb),
                         ("answer_callback_query", None), ("send_photo", send), ("pin_chat_message", None),
                         ("unpin_chat_message", None), ("delete_message", None), ("set_message_reaction", None)):
            self.enterContext(patch.object(bot, name, AsyncMock(side_effect=fn)))
        self.crashes = _Crashes()
        logging.getLogger().addHandler(self.crashes)
        self.addCleanup(logging.getLogger().removeHandler, self.crashes)

        async def is_admin(cid, uid):
            return uid == ADMIN_USER["id"]
        self._is_admin = is_admin

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from handlers import my_dues, players
        self.players, self.md = players, my_dues
        for u in PLAYERS:
            db.upsert_chat_member(CHAT_ID, u["id"], u["first_name"], u.get("username"))
        players._pending_player_input.clear()
        for mod in (self.h, self.hub, self.pay, self.pen, players):
            self.enterContext(patch.object(mod, "is_chat_admin", self._is_admin))
        db.set_web_admin(CHAT_ID, ADMIN_USER["id"], "Admin")
        db.set_web_admin_role(CHAT_ID, ADMIN_USER["id"], "owner")

    def _web(self, path, **body):
        from api.identity import issue_identity_token
        from api.rate_limit import reset_buckets_for_tests
        reset_buckets_for_tests()
        r = self.http.post(f"/api/v1/web/group/{self.gt}/dues{path}",
                           headers={"X-Money-Decimals": "2"},
                           json={**body, "id_token": issue_identity_token(ADMIN_USER["id"])})
        self.assertLess(r.status_code, 500, (self.step, r.text))
        return r

    async def _tap(self, rnd, mid=None):
        if not self.screens:
            return None
        mid = mid or rnd.choice(list(self.screens)[-3:])
        kb, buttons = self.screens[mid]
        # "I've paid" in a private chat is three taps deep: left to chance it
        # came up once in dozens of seasons.
        paying = [b for b in buttons if b.callback_data.startswith(("mydues:r", "mydues:p", "mydues:y"))]
        data = rnd.choice(paying if paying and rnd.random() < .6 else buttons).callback_data
        user = rnd.choice((ADMIN_USER, ADMIN_USER, ADMIN_USER, rnd.choice(PLAYERS)))
        self.step += f" {data} by {user['id']}"
        if data.startswith("mydues:"):              # a private chat has one person in it
            user = next(u for u in USERS if u["id"] == self.where[mid])
        call = make_call(data, user, message_id=mid)
        if data.startswith("mydues:"):
            call.message.chat.id, call.message.chat.type = user["id"], "private"
        owed = {g["rollcall_id"]: g["amount"] for g in dues_svc.by_game(CHAT_ID, user["id"])}
        call.message.reply_markup = kb
        h = self.h
        table = (("dueshub:", self.hub.dues_hub_callback), ("pen_", self.pen.penalty_panel_callback),
                 ("pay_", self.pay.payment_panel_callback), ("duespay:", self.pay.member_button),
                 ("setcol", h.settle_collector_callback), ("settle_confirm:", h.settle_confirm_callback),
                 ("settle_pick:", h.settle_pick_callback), ("settle_fee:", h.settle_fee_callback),
                 ("settle_custom:", h.settle_custom_callback), ("settle_fund:", h.settle_fund_callback),
                 ("settle_sub:", h.settle_fund_callback), ("settle_cupi:", h.settle_collector_upi_callback),
                 ("settle_pen:", h.settle_penalties_callback), ("settle_empty:", h.settle_empty_callback),
                 ("settle_skip:", h.settle_skip_callback), ("settle_now:", h.settle_now_callback),
                 ("cgd_go:", h.cancel_game_dues_confirm_callback), ("played_", self.players.played_callback),
                 ("mydues:", self.md.my_dues_callback), ("ghost_", self.ghost_callback_handler))
        fn = next((f for p, f in table if data.startswith(p)), None)
        if fn is None:
            return None                             # rollcall panels etc.: the voting season's
        answers = get_mock_bot().answer_callback_query
        answers.reset_mock()
        await fn(call)
        self.assertGreaterEqual(answers.call_count, 1, (self.step, "never answered"))
        if data.startswith("mydues:") and data.split(":")[1] == "y":
            _, _, _, game, _ = data.split(":")
            now, self.paid_from = {g["rollcall_id"]: g["amount"] for g in dues_svc.by_game(CHAT_ID, user["id"])}, dict(owed)
            if game != "a" and now != owed:         # only that game was paid
                owed.pop(int(game) or None)
                self.assertEqual(now, owed, self.step)
            if now != self.paid_from:
                self.dm_paid += 1
        return data.split(":")[0]

    def _me(self, user):
        """Someone's own dues page: the games, whom to pay and the balance agree."""
        from api.identity import issue_identity_token
        from api.rate_limit import reset_buckets_for_tests
        reset_buckets_for_tests()
        tok = issue_identity_token(user["id"])
        r = self.http.get(f"/api/v1/web/group/{self.gt}/dues/my", headers={"X-Identity-Token": tok})
        self.assertEqual(r.status_code, 200, (self.step, r.text))
        my = r.json()
        for g in my["games"]:
            self.assertEqual(sum(p["amount"] for p in g["payees"]), g["amount"], (self.step, g))
            self.assertEqual(g["share"] + g["fines"], g["amount"], (self.step, g))
        self.assertEqual(sum(g["amount"] for g in my["games"]), max(0, my["balance"]), self.step)
        return my, tok

    async def season(self, seed):
        rnd = random.Random(seed)
        db.update_chat_settings(CHAT_ID, dues_round_step=rnd.choice((1, 100, 1000)))
        db.add_fund_transaction(CHAT_ID, None, "topup", 50000, "start", 1, "Admin")
        games, seen = [], set()
        everyone = [dict(user_id=u["id"], proxy_name=None, member_name=u["first_name"]) for u in PLAYERS] + \
                   [dict(user_id=None, proxy_name=g, member_name=g) for g in GUESTS]

        async def play():
            rc = await self.start_rc(f"G{len(games)}")
            rc.event_fee = rnd.choice(("300", "1000", "1234.56", "777", None))
            rc.save()
            for u in rnd.sample(PLAYERS, rnd.randint(0, 5)):
                await self.vote_in(u)
            for g in rnd.sample(GUESTS, rnd.randint(0, 3)):
                await self.set_in_for(self.msg(f"/sif {g}"))
            await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
            games.append(rc.id)

        async def hub():
            await self.hub.show(CHAT_ID, None, "home")

        async def web():
            who, rc = rnd.choice(everyone), rnd.choice(games)
            ident = {k: who[k] for k in ("user_id", "proxy_name")}
            path, body = rnd.choice((
                ("/close-game", dict(rollcall_id=rc, subsidy=rnd.choice((0, 0, 5000)))),
                ("/close-game", dict(rollcall_id=rc, subsidy=0)),
                ("/cancel-game", dict(rollcall_id=rc)),
                (f"/game/{rc}/fee", dict(fee=rnd.choice(("500", "₹1,200", "99.99")))),
                (f"/game/{rc}/penalties", dict(people=[dict(ident, tier_name=rnd.choice(("ditch", "late_short", None)))])),
                (f"/game/{rc}/penalty/remove", dict(ident, tier_name="ditch")),
                (f"/game/{rc}/collector", dict(user_id=rnd.choice(PLAYERS)["id"], paid_ground=rnd.random() < .6)),
                (f"/game/{rc}/dismiss", {}),
                ("/mark-paid", dict(who, amount=rnd.choice((None, 5000, 12345)), allow_extra=rnd.random() < .2)),
                ("/mark-paid", dict(who, receiver=rnd.choice((None, "fund", rnd.choice(PLAYERS)["id"])))),
                ("/pay-back", ident), ("/waive", dict(who, amount=rnd.choice((1000, 5000)))),
                ("/adjust", dict(who, amount=rnd.choice((-3000, 2500)), reason="fix")),
                ("/reimburse", dict(who, amount=2000, reason="balls")),
                ("/add-adhoc", dict(who, rollcall_id=rc)),
                ("/add-adhoc", dict(member_name="Zoe", new_name="Zoe", rollcall_id=rc)),
                (f"/game/{rc}/player", ident), (f"/game/{rc}/player", dict(new_name=rnd.choice(("Zoe", "RAJU", "Omar")))),
                (f"/game/{rc}/player/remove", dict(key=rnd.choice(("pzoe", "praju", f"u{PLAYERS[0]['id']}")))),
                ("/new-season", dict(zero_fund=rnd.random() < .5)) if rnd.random() < .3 else ("/pay-back", ident)))
            self.step += f" {path} {body}"
            r = self._web(path, **body)
            return f"web{path.split('/')[-1]}" if r.status_code < 300 else None

        async def private():
            u = rnd.choice(PLAYERS)
            m = self.msg("/my_dues", u)
            m.chat.id, m.chat.type = u["id"], "private"
            await self.h.my_dues(m)
            for _ in range(rnd.randint(0, 5)):      # and on through it
                await self._tap(rnd, max(self.screens))

        async def own_page():
            """The web page of one member: pays one game, or part of it."""
            u = rnd.choice(PLAYERS)
            my, tok = self._me(u)
            if not my["games"]:
                return None
            g = rnd.choice(my["games"])
            part = rnd.choice((g["amount"], max(1, g["amount"] // 3), g["amount"] + 1))
            self.step += f" {u['id']} pays {part} of {g['amount']} for {g['rollcall_id']}"
            r = self.http.post(f"/api/v1/web/group/{self.gt}/dues/self-paid", headers={"X-Money-Decimals": "2"},
                               json={"id_token": tok, "amount": part, "game": g["rollcall_id"]})
            off = dues_svc.get_dues_settings(CHAT_ID).get("dues_self_paid_mode") == "off"
            self.assertEqual(r.status_code, 403 if off else 409 if part > g["amount"] else 200, (self.step, r.text))
            now = {x["rollcall_id"]: x["amount"] for x in self._me(u)[0]["games"]}
            want = {x["rollcall_id"]: x["amount"] for x in my["games"]}
            want[g["rollcall_id"]] -= part if r.status_code == 200 else 0
            self.assertEqual(now, {k: v for k, v in want.items() if v}, self.step)
            return "own page paid" if r.status_code == 200 else None

        async def admin_page():
            """The web's To do → By game: one game of one person, or part of it."""
            from api.identity import issue_identity_token

            def listed():
                s = self.http.get(f"/api/v1/web/group/{self.gt}/dues/summary",
                                  headers={"X-Identity-Token": issue_identity_token(ADMIN_USER["id"])}).json()
                self.assertEqual(sum(g["amount"] for g in s["games"]),
                                 sum(b["balance"] for b in s["balances"] if b["balance"] > 0), self.step)
                return {(g["rollcall_id"], p["user_id"], p["member_name"]): p for g in s["games"] for p in g["people"]}
            from api.rate_limit import reset_buckets_for_tests
            reset_buckets_for_tests()
            was = listed()
            if not was:
                return None
            key = rnd.choice(sorted(was, key=str))
            p, (game, uid, name) = was[key], key
            self.assertEqual(sum(t["amount"] for t in p["to"]), p["amount"], (self.step, p))
            part = rnd.choice((p["amount"], p["amount"], max(1, p["amount"] // 3), p["amount"] + 1))
            to = rnd.choice([None, "fund"] + [t["receiver_uid"] for t in p["to"] if t["receiver_uid"]])
            body = dict(member_name=name, user_id=uid, proxy_name=None if uid else name, game=game,
                        shown=p["amount"], amount=part, receiver=to)
            self.step += f" {body}"
            r = self._web("/mark-paid", **body)
            self.assertEqual(r.status_code, 409 if part > p["amount"] else 200, (self.step, r.text))
            want = {k: x["amount"] for k, x in was.items()}
            if r.status_code == 200:
                want[key] -= part
                if part == p["amount"]:             # the same page, tapped again
                    self.assertEqual(self._web("/mark-paid", **body).status_code, 409, self.step)
                # A collector's own dues move with what they were handed.
                got = {t["receiver_uid"] for t in p["to"]}
                want = {k: v for k, v in want.items() if k[1] not in got or k == key}
            now = {k: x["amount"] for k, x in listed().items() if r.status_code != 200 or k in want}
            self.assertEqual(now, {k: v for k, v in want.items() if v}, self.step)
            return "one game marked" if r.status_code == 200 else None

        async def old_balance():
            u, to = rnd.choice(PLAYERS), rnd.choice((None, *PLAYERS))
            if to is u:
                return None
            pay_to = {"user_id": to and to["id"], "name": to["first_name"] if to else rnd.choice(("Ravi", "Uncle Joe")),
                       "upi": rnd.choice(("old@upi", "me@okaxis")) if not to else rnd.choice((None, "old@upi"))}
            dues_svc.adjust_dues(CHAT_ID, u["first_name"], 3000, "June", 1, "Admin", known_identity=u["id"], pay_to=pay_to)
            return "old balance"

        async def new_upi():
            """The group's address changes: a settled game's stays."""
            done = [c for c in (db.get_game_closure(g) for g in games) if c]
            was = [dues_svc.game_addresses(CHAT_ID, c)["game"] for c in done]
            new = f"upi{rnd.randint(1, 5)}@okaxis"
            had = dues_svc.get_dues_settings(CHAT_ID).get("upi_vpa")
            dues_svc.set_upi(CHAT_ID, new, 1, "Admin")
            now = [dues_svc.game_addresses(CHAT_ID, db.get_game_closure(c["rollcall_id"]))["game"] for c in done]
            if had:
                self.assertEqual(now, was, self.step)
            return "new upi"

        async def typed():
            """An amount, answering whatever question is open."""
            asked = self.players._pending_player_input.get((CHAT_ID, ADMIN_USER["id"]))
            if asked:
                m = self.msg(rnd.choice(("Omar", "raju", "Zoe")), ADMIN_USER)
                m.reply_to_message = type("R", (), {"message_id": asked["mid"]})()
                self.assertTrue(self.players._is_player_reply(m))
                await self.players.player_name_reply(m)
                return "typed name"
            m = self.msg(rnd.choice(("50", "1200", "33.33")), ADMIN_USER)
            if self.pay._is_payment_reply(m):
                await self.pay.payment_partial_reply(m)
                return "typed payment"
            if self.h._is_subsidy_reply(m):
                await self.h.settle_subsidy_reply(m)
                return "typed sum"
            return None

        async def season():
            """A new one starts only when every game is settled."""
            for g in [x["id"] for x in dues_svc.list_unsettled_games(CHAT_ID)["games"]]:
                self._web(f"/game/{g}/fee", fee="600")
                if self._web("/close-game", rollcall_id=g, subsidy=0).status_code >= 400:
                    self._web(f"/game/{g}/dismiss")
            r = self._web("/new-season", zero_fund=rnd.random() < .5)
            self.assertEqual(r.status_code, 200, (self.step, r.text))
            self.assertFalse([b for b in db.get_all_dues_balances(CHAT_ID) if b["balance"]], self.step)
            games.clear()
            await play()

        await play()
        for i in range(140):
            act = rnd.choice((play, hub, web, web, typed, private, own_page, admin_page, new_upi, old_balance) + (self._tap,) * 12) if i % 70 != 69 else season
            if act is play and len(games) >= 6:
                continue
            self.step = f"seed {seed} step {i} {getattr(act, '__name__', act)}"
            self.crashes.seen.clear()
            self.bs._rate_limits.clear()
            done = await (act(rnd) if act == self._tap else act())
            await live_sync.sync_chat(CHAT_ID)
            self.assertEqual(self.crashes.seen, [], self.step)
            self.check(self.step)
            seen.add(done or act.__name__)
            if self.dm_paid:
                seen.add("mydues paid")
        return seen

    async def test_random_taps(self):
        must = {"settle_confirm", "pay_full", "pen_g", "duespay", "season", "webclose-game", "webmark-paid",
                "played_a", "webplayer", "pay_game", "mydues paid", "own page paid", "one game marked", "new upi", "old balance"}
        seen, seed = set(), 0
        # More seasons until each of these was tapped at least once.
        while seed < len(SEEDS) or (must - seen and seed < 40):
            with self.subTest(seed=seed):
                seen |= await self.season(seed)
            seed += 1
        self.assertEqual(must - seen, set())
