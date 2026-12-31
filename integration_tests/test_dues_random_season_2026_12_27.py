"""Seasons of random money actions, checked after every step: nobody can end
up owing one amount and being told another, no credit appears by accident, and
the nightly audit stays clean (owner: "it needs to be perfect")."""
import os
import random

import data_audit
import db
import money
from exceptions import duesGameAlreadyClosed, duesNothingToClose, duesTooMuch, incorrectParameter, parameterMissing
from helpers import ADMIN_USER, CHAT_ID, USERS
from services import dues as dues_svc
from services import players
from test_dues_one_message_2026_12_27 import _Hub

SEEDS = range(int(os.environ.get("DUES_SEEDS", "4")))
# parameterMissing: a marked no-show has to confirm their next IN, so a game
# here can end with nobody in it.
REFUSED = (duesTooMuch, parameterMissing, incorrectParameter, duesGameAlreadyClosed, duesNothingToClose)


class TestRandomSeason(_Hub):

    def setUp(self):
        was = money.EXACT
        money.EXACT = True
        self.addCleanup(setattr, money, "EXACT", was)
        super().setUp()

    def check(self, step):
        rows = dues_svc.all_dues(CHAT_ID)["balances"]
        for b in rows:
            uid, name, bal = b["user_id"], b["member_name"], b["balance"]
            entries = db.get_dues_entries(CHAT_ID, user_id=uid, member_name=None if uid else name, limit=10_000)
            self.assertEqual(sum(e["amount"] for e in entries), bal, (step, name))
            parts = dues_svc.payees(CHAT_ID, uid, None if uid else name)
            self.assertEqual(sum(p["amount"] for p in parts), max(0, bal), (step, name, parts))
            self.assertTrue(all(p["amount"] > 0 for p in parts), (step, parts))
            games = dues_svc.by_game(CHAT_ID, uid, None if uid else name)
            self.assertEqual(sum(g["amount"] for g in games), max(0, bal), (step, name, games))
            for g in games:         # one game and the rest are the whole
                both = [sum(p["amount"] for p in dues_svc.payees_for(CHAT_ID, uid, None if uid else name, g["rollcall_id"], past))
                        for past in (False, True)]
                self.assertEqual((both[0], sum(both)), (g["amount"], bal), (step, name, g))
            self.assertEqual(bool(dues_svc.credit_reason(CHAT_ID, uid, name)), bal < 0, (step, name))
        self.assertEqual(data_audit.check_money(CHAT_ID), [], step)

    async def season(self, seed):
        rnd = random.Random(seed)
        db.update_chat_settings(CHAT_ID, dues_round_step=rnd.choice((1, 100, 1000)))
        db.add_fund_transaction(CHAT_ID, None, "topup", 50000, "start", 1, "Admin")
        games, seen = [], set()
        people = USERS[:6]

        def person():
            return rnd.choice(people)

        async def play():
            who = rnd.sample(people, rnd.randint(2, 6))
            rc = await self._ended_game(f"G{len(games)}", str(rnd.choice((300, 1000, 1234.56, 777))), who)
            if rnd.random() < .7:
                dues_svc.set_collector(CHAT_ID, "", rnd.random() < .6, 1, "Admin", rollcall_id=rc,
                                       known_identity=rnd.choice(who)["id"],
                                       collector_upi=rnd.choice((None, "me@okaxis")))
            games.append(rc)

        async def settle():
            rc = rnd.choice(games)
            p = dues_svc.game_preview(CHAT_ID, rc)
            res = await dues_svc.close_game(CHAT_ID, rnd.choice((0, 0, 5000)), 1, "Admin", target_rollcall_id=rc)
            self.assertEqual(res["per_head"] * res["in_count"],
                             res["ground_cost"] - res["subsidy"] + res["remainder"])
            self.assertEqual(p["ground_cost"], res["ground_cost"])

        def penalties():
            u = person()
            dues_svc.save_penalties(CHAT_ID, rnd.choice(games), [(
                {"_identity": u["id"], "member_name": u["first_name"]},
                rnd.choice(("ditch", "late_short", "late_long", None)))], 1, "Admin")

        def pay():
            u = person()
            owed = db.get_dues_balance(CHAT_ID, user_id=u["id"])
            amount = rnd.choice((None, owed, owed // 2, 5000))
            extra = rnd.random() < .15
            try:
                dues_svc.mark_paid(CHAT_ID, "", 1, "Admin", amount=amount, is_admin=True, known_identity=u["id"],
                                   receiver=rnd.choice((None, None, "fund", person()["id"])), allow_extra=extra)
            finally:
                now = db.get_dues_balance(CHAT_ID, user_id=u["id"])
                if not extra and owed > 0:
                    self.assertGreaterEqual(now, 0, "a payment left a credit nobody asked for")

        def self_paid():
            u = person()
            dues_svc.self_paid(CHAT_ID, u["id"], u["first_name"])
            self.assertEqual(db.get_dues_balance(CHAT_ID, user_id=u["id"]) <= 0, True)

        def reverse():
            dues_svc.cancel_game_credit(CHAT_ID, rnd.choice(games), 1, "Admin")

        def pay_back():
            u = person()
            dues_svc.pay_back(CHAT_ID, "", 1, "Admin", known_identity=u["id"])
            self.assertEqual(db.get_dues_balance(CHAT_ID, user_id=u["id"]), 0)

        def waive():
            dues_svc.waive(CHAT_ID, "", rnd.choice((1000, 5000)), "", 1, "Admin", known_identity=person()["id"])

        def collector():
            dues_svc.set_collector(CHAT_ID, "", rnd.random() < .5, 1, "Admin", rollcall_id=rnd.choice(games),
                                   known_identity=person()["id"])

        def pay_game():
            """From a settled game's post: that game only, or only the rest."""
            u, rc, past = person(), rnd.choice(games), rnd.random() < .4
            was = {g["rollcall_id"]: g["amount"] for g in dues_svc.by_game(CHAT_ID, u["id"])}
            due = sum(n for g, n in was.items() if (g != rc) == past)
            dues_svc.mark_paid(CHAT_ID, "", 1, "Admin", is_admin=True, known_identity=u["id"], game=rc, past=past,
                               receiver=rnd.choice((None, None, "fund", person()["id"])))
            now = {g["rollcall_id"]: g["amount"] for g in dues_svc.by_game(CHAT_ID, u["id"])}
            self.assertEqual(sum(now.values()), sum(was.values()) - due)
            self.assertEqual({g: n for g, n in was.items() if (g != rc) != past},
                             {g: n for g, n in now.items() if (g != rc) != past}, "it paid for another game")

        def old_balance():
            """From before the bot: owed to the group, a member, or somebody outside."""
            u, to = person(), rnd.choice((None, person()))
            if to is u:
                return
            pay_to = rnd.choice((None, {"user_id": to and to["id"], "name": to["first_name"] if to else rnd.choice(("Ravi", "Uncle Joe")),
                       "upi": rnd.choice(("old@upi", "me@okaxis")) if not to else rnd.choice((None, "old@upi"))}))
            dues_svc.adjust_dues(CHAT_ID, u["first_name"], rnd.choice((3000, 4550)), "June", 1, "Admin",
                                 known_identity=u["id"], pay_to=pay_to)

        def someone_played():
            rc, u = rnd.choice(games), person()
            on = players.added(rc)
            if on and rnd.random() < .4:
                players.remove(CHAT_ID, rc, rnd.choice(list(on)), 1, "Admin")
            else:
                players.add(CHAT_ID, rc, 1, "Admin", user_id=u["id"])

        await play()
        acts = [play, settle, settle, old_balance, old_balance, pay_game, pay_game, someone_played, penalties, penalties, pay, pay, pay, self_paid, reverse, pay_back, waive, collector]
        for i in range(70):
            act = rnd.choice(acts)
            if act is play and len(games) >= 6:
                continue
            step = f"seed {seed} step {i} {act.__name__}"
            try:
                r = act()
                if r is not None:
                    await r
                seen.add(act.__name__)
            except REFUSED:
                pass
            self.check(step)
        self.rebuild(f"seed {seed}")
        return seen

    def rebuild(self, step):
        """Lose the season's money and put it back from the dues record."""
        from services import dues_record
        text = dues_record.build(CHAT_ID)

        def books():
            return ({(b["user_id"], b["member_name"]): (b["balance"], dues_svc.payees(CHAT_ID, b["user_id"], b["member_name"]))
                     for b in db.get_all_dues_balances(CHAT_ID)}, db.get_fund_balance(CHAT_ID), dues_svc.unsettled_games(CHAT_ID))
        was = books()
        with db._cursor(commit=True) as cur:
            for table in ("dues_entries", "fund_transactions", "game_closures"):
                cur.execute(f"DELETE FROM {table}")
        got = dues_record.restore(CHAT_ID, text, apply=True)
        self.assertEqual((got["wrong"], got["unlinked"]), ([], 0), step)
        self.assertEqual(books(), was, (step, "after a rebuild"))

    async def test_random_seasons(self):
        done = set()
        for seed in SEEDS:
            with self.subTest(seed=seed):
                done |= await self.season(seed)
        self.assertEqual(done, {"play", "settle", "penalties", "pay", "self_paid", "reverse", "pay_back", "waive", "collector",
                                "pay_game", "someone_played", "old_balance"})
