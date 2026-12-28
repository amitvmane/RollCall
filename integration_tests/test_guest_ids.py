"""
Permanent guest ids, step 1 (services/guest_ids): worked out beside the names
and used by nothing. On an aged group with renames, merges, splits, no-shows,
late marks and money, every number counted through the ids must equal what the
group sees; an id stays with its person; and the comparison must bite.
"""
import asyncio
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import db
from exceptions import incorrectParameter, parameterMissing
from helpers import ADMIN_USER, CHAT_ID, USERS
from services import dues as dues_svc, ghost as ghost_svc, guest_ids, identity as identity_svc, rename
from test_data_audit_legacy import LegacyGroup, _exec

A, B, C = USERS[:3]
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
WHO = {"admin_user_id": ADMIN_USER["id"], "admin_name": "Admin"}


def _ids():
    return {r["name_key"]: r["guest_id"] for r in guest_ids._rows(
        f"SELECT name_key, guest_id FROM guest_names WHERE chat_id = {db.ph()}", CHAT_ID)}


def _guest(gid):
    return guest_ids._rows(f"SELECT * FROM guests WHERE id = {db.ph()}", gid)[0]


class TestGuestIds(LegacyGroup):

    async def _season(self):
        """The aged group, plus everything that can happen to a guest's name."""
        await self.build()
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        g1 = await self._game(ins=[A, B], guests=["Mohn", "+1"], fee=300, title="G1")
        await dues_svc.close_game(CHAT_ID, subsidy=0, admin_uid=ADMIN_USER["id"], admin_name="Admin",
                                  target_rollcall_id=g1)
        await self._game(ins=[A], guests=["mohn", "+1", "Zubin"], title="G2")
        g3 = await self._game(ins=[A], guests=["Mohn", "Pinto"], title="G3")
        ghost_svc.review_session(CHAT_ID, g3, {"Pinto"})
        g4 = await self._game(ins=[A, B], guests=["Mohn", "Zubi"], title="G4")
        db.set_late_arrival(CHAT_ID, g4, "pmohn", None, "Mohn", ADMIN_USER["id"])
        return g1, g3, g4

    def ok(self):
        guest_ids.build(CHAT_ID)
        r = guest_ids.compare(CHAT_ID)
        self.assertEqual(r["problems"], [])
        return r

    async def test_every_number_is_the_same_through_every_change(self):
        g1, g3, g4 = await self._season()
        r = self.ok()
        self.assertGreater(r["numbers"], 100)
        mohn = _ids()["mohn"]

        await rename.rename(CHAT_ID, "Mohn ( Boss Friend )", guest="Mohn", **WHO)
        self.ok()
        ids = _ids()
        self.assertEqual({ids["mohn"], ids["mohn ( boss friend )"]}, {mohn})      # a new name, the same guest
        self.assertEqual(_guest(mohn)["name"], "Mohn ( Boss Friend )")

        identity_svc.link_identities(CHAT_ID, "Zubi", canonical_proxy_name="Zubin",
                                     admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        self.ok()
        ids = _ids()
        self.assertEqual(_guest(ids["zubi"])["merged_into_guest_id"], ids["zubin"])
        self.assertEqual(_guest(ids["raju"])["member_user_id"], C["id"])

        await rename.split(CHAT_ID, "Mohn ( Boss Friend )", "Mohn", [g1], **WHO)
        self.ok()
        ids = _ids()
        self.assertEqual(ids["mohn ( boss friend )"], mohn)
        self.assertNotEqual(ids["mohn"], mohn)                                   # someone else: a new id
        on = {(r["rollcall_id"], r["name_key"]): r["guest_id"] for r in guest_ids._rows("SELECT * FROM guest_games")}
        self.assertEqual(on[(g1, "mohn")], ids["mohn"])
        self.assertNotIn((g1, "mohn ( boss friend )"), on)

        identity_svc.unmerge_identity(CHAT_ID, "Zubi", admin_user_id=ADMIN_USER["id"], admin_name="Admin")
        self.ok()
        self.assertIsNone(_guest(_ids()["zubi"])["merged_into_guest_id"])

    async def test_running_it_again_writes_nothing(self):
        await self._season()
        guest_ids.build(CHAT_ID)
        before = [guest_ids._rows(f"SELECT * FROM {t} ORDER BY 1, 2") for t in ("guests", "guest_names", "guest_games")]
        guest_ids.build(CHAT_ID)
        self.assertEqual(before, [guest_ids._rows(f"SELECT * FROM {t} ORDER BY 1, 2")
                                  for t in ("guests", "guest_names", "guest_games")])

    async def test_a_wrong_id_is_caught(self):
        g1, *_ = await self._season()
        self.ok()
        ids = _ids()
        _exec("UPDATE guest_games SET guest_id = ? WHERE rollcall_id = ? AND name_key = 'mohn'", ids["zubin"], g1)
        problems = "\n".join(guest_ids.compare(CHAT_ID)["problems"])
        for what in ("Mohn: Played", "Mohn: Balance", "Zubin: Played", "review says"):
            self.assertIn(what, problems)
        _exec("DELETE FROM guest_games WHERE rollcall_id = ? AND name_key = 'mohn'", g1)
        _exec("DELETE FROM guest_names WHERE name_key = 'mohn'")
        self.assertIn("no id: Mohn", "\n".join(guest_ids.compare(CHAT_ID)["problems"]))

    async def test_it_lists_what_it_cannot_know(self):
        await self._season()
        await self.start_rc("G5")
        await self.set_in_for(self.msg("/sif +1 mohans friend", ADMIN_USER))
        for note in ("K", "M"):
            await self.set_in_for(self.msg(f"/sif Quin {note}", ADMIN_USER))
            await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
            await self.start_rc("Later")
        guest_ids.build(CHAT_ID)
        u = guest_ids.unclear(CHAT_ID)
        self.assertEqual([(s["title"], s["note"]) for s in u["stand_ins"]],
                         [("G1", ""), ("G2", ""), ("G5", "mohans friend")])
        self.assertEqual(u["noted"], [("Quin", {"k": 1, "m": 1})])
        self.assertTrue(any({"Zubin", "Zubi"} == set(p) for p in u["alike"]), u["alike"])

    @unittest.skipIf((os.environ.get("DATABASE_URL") or "").startswith("postgres"), "reads SQLite snapshots")
    async def test_the_command_leaves_the_backup_alone(self):
        await self._season()
        import config
        tmp = tempfile.mkdtemp(prefix="guest_ids_test_")
        try:
            snap = os.path.join(tmp, "snap.db")
            with sqlite3.connect(config.DATABASE_URL.replace("sqlite:///", "")) as s, sqlite3.connect(snap) as d:
                s.backup(d)
            with open(snap, "rb") as fh:
                before = fh.read()
            r = await asyncio.to_thread(
                subprocess.run, [sys.executable, os.path.join(ROOT, "scripts", "guest_ids_check.py"), snap],
                capture_output=True, text=True, timeout=300,
                env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")})
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("Every number is the same with ids", r.stdout)
            self.assertIn("Who was this? (2)", r.stdout)
            with open(snap, "rb") as fh:
                self.assertEqual(fh.read(), before)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestRandomGuestLives(LegacyGroup):
    """Random renames, merges, splits, no-shows, late marks and money, every
    number compared after each step (GUEST_SEEDS=100 for a long run)."""

    async def life(self, seed):
        rnd = random.Random(seed)
        names = ["Mohn", "mohn", "Mohn ( Boss Friend )", "Zubin", "Zubi", "+1", "Quin", "Émile"]
        games, done = [], set()

        async def play():
            rc = await self.start_rc(f"G{len(games)}")
            for n in rnd.sample(names, rnd.randint(1, 4)):
                if n.casefold() not in {r["name"].casefold() for r in guest_ids._rows(
                        f"SELECT name FROM proxy_users WHERE rollcall_id = {db.ph()}", rc.id)}:
                    db.add_or_update_proxy_user(rc.id, n, rnd.choice(("in", "in", "in", "out", "maybe")))
            await self.vote_in(rnd.choice((A, B, C)))
            games.append(rc.id)
            rc._load_users_from_db()
            await self.end_roll_call(self.msg("/erc played", ADMIN_USER))

        def on(rc):
            return [r["name"] for r in guest_ids._rows(
                f"SELECT name FROM proxy_users WHERE rollcall_id = {db.ph()} AND status = 'in' ORDER BY name", rc)]

        def mark():
            rc = rnd.choice(games)
            for n in on(rc):
                if rnd.random() < .3:
                    db.add_ghost_event(rc, CHAT_ID, None, n, n)
                    db.increment_ghost_count(CHAT_ID, -1, n, proxy_name=n)
                elif rnd.random() < .3:
                    db.set_late_arrival(CHAT_ID, rc, "p" + n.lower(), None, n, 1)

        def money():
            rc = rnd.choice(games)
            for n in on(rc):
                db.add_dues_entry(CHAT_ID, rc, None, n, "game_fee", rnd.randint(100, 900), None, 1, "Admin")
            db.add_dues_entry(CHAT_ID, None, None, rnd.choice(names), "payment", -rnd.randint(1, 500), None, 1, "Admin")

        def merge():
            to = rnd.choice(({"canonical_user_id": C["id"]}, {"canonical_proxy_name": rnd.choice(names)}))
            identity_svc.link_identities(CHAT_ID, rnd.choice(names), **to, **WHO)

        def unmerge():
            identity_svc.unmerge_identity(CHAT_ID, rnd.choice(names), **WHO)

        async def renamed():
            await rename.rename(CHAT_ID, rnd.choice([*names, "Tariq", "Umar"]), guest=rnd.choice(names), **WHO)

        async def split():
            who = rnd.choice(names)
            rows = rename.games(CHAT_ID, who)["games"]
            picked = [g["rollcall_id"] for g in rnd.sample(rows, rnd.randint(1, len(rows)))] if rows else []
            await rename.split(CHAT_ID, who, rnd.choice([*names, "Vik"]), picked, **WHO)

        for _ in range(3):
            await play()
        for i in range(45):
            act = rnd.choice((play, mark, money, money, merge, unmerge, renamed, renamed, split, split))
            try:
                r = act()
                if r is not None:
                    await r
                done.add(act.__name__)
            except (incorrectParameter, parameterMissing):
                pass
            guest_ids.build(CHAT_ID)
            self.assertEqual(guest_ids.compare(CHAT_ID)["problems"], [], f"seed {seed} step {i} {act.__name__}")
        return done

    async def test_random_lives(self):
        done = set()
        for seed in range(int(os.environ.get("GUEST_SEEDS", "3"))):
            with self.subTest(seed=seed):
                done |= await self.life(seed)
        self.assertEqual(done, {"play", "mark", "money", "merge", "unmerge", "renamed", "split"})
