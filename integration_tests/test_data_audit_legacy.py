"""
The data audit (rollCall/data_audit.py) on a database shaped like prod's past.

Why: the 2026-12-10 stats bug ("Played 53, Voted in 43") passed every test
because every test builds fresh data, where a counter and the history it
summarises agree. Prod has groups older than the counters, merged guests,
cancelled and no-show games, waitlist finishes, renumbered rollcalls, money.
This builds all of that through the real handlers, then AGES it the way prod
is aged — the counter tables wiped, as for anyone who played before they
existed — and requires every audit check to pass. Any new number that reads a
counter, or any two screens that disagree, fails here in CI.

The second half proves each check is not vacuous: break one thing, the
matching check names it. The last test runs the nightly CLI itself
(scripts/data_audit.py) on a copy of this database, including the ledger
fingerprint catching an edited row in an append-only table.
"""
import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import data_audit
import db
from helpers import IntegrationBase, ADMIN_USER, CHAT_ID, USERS
from services import dues as dues_svc, ghost as ghost_svc, identity as identity_svc

A, B, C, D, E, F, G = USERS[:7]
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _exec(sql, *args):
    with db._cursor(commit=True) as cur:
        cur.execute(sql.replace("?", db.ph()), args)


class LegacyGroup(IntegrationBase):
    """A group with two years of history, built then aged."""

    async def _game(self, ins=(), outs=(), maybes=(), guests=(), fee=None, title="Game"):
        await self.start_rc(title)
        if fee:
            await self.event_fee(self.msg(f"/event_fee {fee}", ADMIN_USER))
        for u in ins:
            await self.vote_in(u)
        for u in outs:
            await self.vote_out(u)
        for u in maybes:
            await self.vote_maybe(u)
        for g in guests:
            await self.set_in_for(self.msg(f"/sif {g}", ADMIN_USER))
        rc_id = self.rc().id
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        return rc_id

    async def build(self):
        # The pre-counter era: games, a guest, people who only ever said OUT.
        await self._game(ins=[A, B, C], outs=[D], guests=["Raju"])
        await self._game(ins=[A, B], maybes=[C], outs=[D])
        await self._game(ins=[A, C], guests=["Raju"])
        # A flip-flopper: many taps, one answer.
        await self.start_rc("Flip-flop")
        for _ in range(3):
            await self.vote_in(B)
            await self.vote_out(B)
        await self.vote_in(A)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        # Rained off: never counts.
        await self.start_rc("Rained off")
        await self.vote_in(A)
        await self.cancel_roll_call(self.msg("/xrc rain", ADMIN_USER))
        # A no-show, reviewed (G: one absence reaches the group's limit, so
        # G can't vote IN again — realistic, and kept off everyone else).
        no_show = await self._game(ins=[A, G])
        ghost_svc.review_session(CHAT_ID, no_show, {G["id"]})
        # Ended on the waitlist.
        await self.start_rc("Full")
        await self.wait_limit(self.msg("/set_limit 2", ADMIN_USER))
        for u in (A, B, C):
            await self.vote_in(u)
        await self.end_roll_call(self.msg("/erc played", ADMIN_USER))
        # Wipe the counters: this is what every member who played before
        # 2026-06-03 looks like in prod.
        _exec("DELETE FROM user_stats")
        _exec("DELETE FROM proxy_stats")

        # The counter era: a paid game, then money moving.
        await self._game(ins=[A, B, C, E], guests=["Raju"], fee=400, title="Paid")
        await dues_svc.close_game(CHAT_ID, subsidy=0, admin_uid=ADMIN_USER["id"],
                                  admin_name="Admin")
        dues_svc.mark_paid(CHAT_ID, A["first_name"], actor_uid=ADMIN_USER["id"],
                           actor_name="Admin", amount=50, is_admin=True)
        dues_svc.fund_topup(CHAT_ID, 500, "sponsor", admin_uid=ADMIN_USER["id"], admin_name="Admin")
        dues_svc.log_expense(CHAT_ID, 120, "balls", admin_uid=ADMIN_USER["id"], admin_name="Admin")
        # The guest turns out to be C — merged after the fact.
        identity_svc.link_identities(CHAT_ID, "Raju", canonical_user_id=C["id"],
                                     admin_user_id=ADMIN_USER["id"], admin_name="Admin")

        # Two open at once; the first ends, the second is renumbered.
        await self.start_rc("First")
        await self.start_rc("Second")
        await self.vote_in(A)
        await self.end_roll_call(self.msg("/erc 1 played", ADMIN_USER))
        # The one still open: a limit, a promotion, teams, a drop after teams.
        db.update_chat_settings(CHAT_ID, teams_enabled=1)
        await self.wait_limit(self.msg("/set_limit 3", ADMIN_USER))
        for u in (B, C, D, E):
            await self.vote_in(u)
        await self.vote_out(D)                       # E is promoted
        from services import teams as teams_svc
        teams_svc.form(self.rc(), 2, actor="Admin", actor_id=1)
        await self.vote_out(B)                       # a vacancy on the sheet
        await self.vote_in(F)                        # fills it
        # An owner, and a group that trusts only its own admin list.
        db.set_web_admin(CHAT_ID, ADMIN_USER["id"], "Admin")
        db.set_web_admin_role(CHAT_ID, ADMIN_USER["id"], "owner")
        db.update_chat_settings(CHAT_ID, admin_source="local")
        self.mgr.clear_cache()


class TestAuditPassesOnOldData(LegacyGroup):

    async def test_every_check_passes_on_aged_data(self):
        await self.build()
        found = data_audit.run_chat(CHAT_ID)
        self.assertEqual(found, {k: [] for k in data_audit.CHECKS})
        self.assertIn(CHAT_ID, data_audit.audited_chats())

    async def test_the_old_data_is_really_old(self):
        """Guard the fixture: if building it stops wiping the counters, this
        test stops testing what it says."""
        await self.build()
        from services import stats as stats_svc
        p = stats_svc.personal_stats(CHAT_ID, A["id"])
        self.assertGreater(p["total_sessions_voted"], 5)
        with db._cursor() as cur:
            cur.execute(f"SELECT COALESCE(SUM(total_rollcalls), 0) AS n FROM user_stats "
                        f"WHERE chat_id = {db.ph()} AND user_id = {db.ph()}", (CHAT_ID, A["id"]))
            self.assertLess(int(dict(cur.fetchone())["n"]), p["total_sessions_voted"])


class TestGuestNameInTwoSpellings(LegacyGroup):
    """Prod 2026-12-15: a guest added as "Mohan" in some games and "mohan" in
    others is one person on the leaderboard and in streaks (both match names
    case-insensitively), but /stats matched the exact spelling — leaderboard
    4/4, /stats 3/3, "best streak 2, played 1"."""

    async def test_stats_card_counts_every_spelling(self):
        from services import stats as stats_svc
        await self._game(ins=[A], guests=["Mohan"])
        await self._game(ins=[A], guests=["mohan"])
        await self._game(ins=[A], guests=["Mohan"])
        p = stats_svc.proxy_stats(CHAT_ID, "Mohan")
        self.assertEqual((p["sessions_attended"], p["total_sessions_voted"]), (3, 3))
        self.assertEqual(p["best_streak"], 3)
        board = stats_svc.leaderboard(CHAT_ID, limit=100, players_only=False)["entries"]
        mohan = [e for e in board if (e["display_name"] or "").lower() == "mohan"]
        self.assertEqual(len(mohan), 1)
        self.assertEqual((mohan[0]["sessions_attended"], mohan[0]["total_sessions_voted"]), (3, 3))
        self.assertEqual(data_audit.check_stats(CHAT_ID), [])


class TestEachCheckBites(LegacyGroup):
    """Break one thing; the matching check must name it."""

    async def asyncSetUp(self):
        await self.build()

    def test_stats_counter_regression(self):
        from services import stats as stats_svc
        real = stats_svc.personal_stats

        def counter_voted(chat_id, uid):           # the 2026-12-10 bug, reintroduced
            p = dict(real(chat_id, uid))
            p["total_sessions_voted"] = max(p["sessions_attended"] - 1, 0)
            return p
        with patch.object(stats_svc, "personal_stats", counter_voted):
            fails = data_audit.check_stats(CHAT_ID)
        self.assertTrue(any("voted in" in f for f in fails), fails)

    def test_no_shows_card_and_board_disagree(self):
        # The guest-capitals bug, reintroduced: /stats reads one spelling's
        # no-show row, the 👻 board both.
        _exec("INSERT INTO ghost_records (chat_id, user_id, proxy_name, user_name, ghost_count) "
              "VALUES (?, -1, 'RAJU', 'RAJU', 2)", CHAT_ID)
        self.assertEqual(data_audit.check_stats(CHAT_ID), [])

        from services import guest_ids, identity
        with patch.object(identity, "combined_ghost_count", return_value=0):
            fails = data_audit.check_stats(CHAT_ID)
        self.assertTrue(any("no-shows on /stats" in f for f in fails), fails)
        board = db.get_ghost_leaderboard
        # Both wrong together: the count through the names alone still tells.
        with patch.object(db, "get_ghost_leaderboard", lambda *a, **k: board(*a, **k)[1:]):
            fails = guest_ids.compare(CHAT_ID)["problems"]
        self.assertTrue(any("No-shows" in f for f in fails), fails)

    def test_team_versions_after_the_game_or_too_many(self):
        open_id = self.rc().id
        ended_id = data_audit._one(
            f"SELECT MAX(id) FROM rollcalls WHERE chat_id = {db.ph()} AND is_active = "
            f"{'FALSE' if db.db_type == 'postgresql' else '0'}", CHAT_ID)
        self.assertEqual(data_audit.check_rollcalls(CHAT_ID), [])

        def put(rid, no):
            _exec("INSERT INTO rollcall_team_versions (rollcall_id, version_no, teams_count, sheet, "
                  "published_by) VALUES (?, ?, 2, '[]', 'Admin')", rid, no)
        put(ended_id, 1)
        for no in range(1, db.TEAM_VERSIONS_KEPT + 2):
            put(open_id, no)
        fails = data_audit.check_rollcalls(CHAT_ID)
        self.assertTrue(any(f"game {ended_id}: 1 saved team version(s) after it ended" in f for f in fails), fails)
        self.assertTrue(any(f"game {open_id}: {db.TEAM_VERSIONS_KEPT + 1} saved team versions" in f
                            for f in fails), fails)

    def test_money_closure_that_does_not_add_up(self):
        _exec("UPDATE game_closures SET remainder = remainder + 7 WHERE chat_id = ?", CHAT_ID)
        fails = data_audit.check_money(CHAT_ID)
        self.assertTrue(any("closure" in f for f in fails), fails)

    def test_money_list_and_own_balance_disagree(self):
        real = db.get_dues_balance
        with patch.object(db, "get_dues_balance", lambda *a, **k: real(*a, **k) + 1):
            fails = data_audit.check_money(CHAT_ID)
        self.assertTrue(any("own balance" in f for f in fails), fails)

    def test_someone_waiting_while_a_spot_is_free(self):
        rid = self.rc().id
        _exec("UPDATE rollcalls SET in_list_limit = 9 WHERE id = ?", rid)
        _exec("UPDATE users SET status = 'waitlist', wait_pos = 1 WHERE rollcall_id = ? AND user_id = ?",
              rid, C["id"])
        self.mgr.clear_cache()
        fails = data_audit.check_rollcalls(CHAT_ID)
        self.assertTrue(any("spot(s) are free" in f for f in fails), fails)

    def test_over_the_limit(self):
        _exec("UPDATE rollcalls SET in_list_limit = 1 WHERE id = ?", self.rc().id)
        self.mgr.clear_cache()
        fails = data_audit.check_rollcalls(CHAT_ID)
        self.assertTrue(any("over a limit" in f for f in fails), fails)

    def test_team_sheet_with_a_stranger(self):
        rid = self.rc().id
        _exec("UPDATE rollcalls SET teams_count = 2 WHERE id = ?", rid)
        from services import teams as teams_svc
        with patch.object(teams_svc, "view", lambda rc, now=None: {
                "teams": [{"players": [{"key": "u424242"}]}]}):
            fails = data_audit.check_rollcalls(CHAT_ID)
        self.assertTrue(any("team sheet" in f for f in fails), fails)

    def test_local_group_without_an_owner(self):
        _exec("UPDATE web_admins SET role = 'admin' WHERE chat_id = ?", CHAT_ID)
        fails = data_audit.check_admins(CHAT_ID)
        self.assertTrue(any("no owner" in f for f in fails), fails)

    def test_ledger_row_edited_or_deleted(self):
        before = data_audit.ledger_fingerprint()
        self.assertTrue(before["dues_entries"] and before["fund_transactions"])
        self.assertEqual(data_audit.ledger_changes(before, data_audit.ledger_fingerprint()), [])
        first = min(before["dues_entries"], key=int)
        _exec("UPDATE dues_entries SET amount = amount + 1 WHERE id = ?", int(first))
        _exec("DELETE FROM fund_transactions WHERE id = ?", int(min(before["fund_transactions"], key=int)))
        fails = data_audit.ledger_changes(before, data_audit.ledger_fingerprint())
        self.assertTrue(any("dues_entries: 1 row(s) changed" in f for f in fails), fails)
        self.assertTrue(any("fund_transactions: 1 row(s) deleted" in f for f in fails), fails)

    def test_a_crashing_check_is_a_problem_not_a_pass(self):
        with patch.object(db, "get_all_dues_balances", side_effect=RuntimeError("boom")):
            found = data_audit.run_chat(CHAT_ID, only=("money",))
        self.assertTrue(found["money"] and "crashed" in found["money"][0])


@unittest.skipIf((os.environ.get("DATABASE_URL") or "").startswith("postgres"),
                 "the nightly CLI audits SQLite snapshots")
class TestNightlyCli(LegacyGroup):
    """scripts/data_audit.py, as the db-backup sidecar runs it."""

    def _snapshot(self, folder):
        path = os.path.join(folder, "rollcall-20261210-000000.db")
        import config
        src = config.DATABASE_URL.replace("sqlite:///", "")
        with sqlite3.connect(src) as s, sqlite3.connect(path) as d:
            s.backup(d)
        return path

    def _run(self, snap, state, *extra):
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")}
        return subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "data_audit.py"),
                               snap, "--quiet", "--state-dir", state, *extra],
                              capture_output=True, text=True, env=env, timeout=300)

    async def test_ownerless_group_is_reported_although_the_copy_repairs_it(self):
        """init_db's boot repair promotes an owner — on the audit's copy too.
        The CLI reads the raw copy first so the real state is still seen."""
        await self.build()
        _exec("UPDATE web_admins SET role = 'admin' WHERE chat_id = ?", CHAT_ID)
        tmp = tempfile.mkdtemp(prefix="audit_cli_")
        try:
            snap = await asyncio.to_thread(self._snapshot, tmp)
            r = await asyncio.to_thread(self._run, snap, os.path.join(tmp, "state"))
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("no owner", r.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    async def test_an_accepted_ledger_change_stops_failing(self):
        """After a restore or merge someone checked: make data-audit-accept."""
        await self.build()
        tmp = tempfile.mkdtemp(prefix="audit_cli_")
        try:
            state = os.path.join(tmp, "state")
            snap = await asyncio.to_thread(self._snapshot, tmp)
            self.assertEqual((await asyncio.to_thread(self._run, snap, state)).returncode, 0)
            with sqlite3.connect(snap) as c:
                c.execute("DELETE FROM fund_transactions WHERE id = (SELECT MIN(id) FROM fund_transactions)")
            r = await asyncio.to_thread(self._run, snap, state)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn("make data-audit-accept", r.stdout)
            r = await asyncio.to_thread(self._run, snap, state, "--accept-ledger")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual((await asyncio.to_thread(self._run, snap, state)).returncode, 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    async def test_nightly_run_records_ok_then_catches_an_edited_ledger_row(self):
        await self.build()
        tmp = tempfile.mkdtemp(prefix="audit_cli_")
        try:
            state = os.path.join(tmp, "state")
            snap = await asyncio.to_thread(self._snapshot, tmp)
            r = await asyncio.to_thread(self._run, snap, state)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            with open(os.path.join(state, "last.json")) as fh:
                last = json.load(fh)
            self.assertEqual((last["status"], last["problems"]), ("OK", 0))
            self.assertGreaterEqual(last["groups"], 1)
            with open(os.path.join(state, "ledger.json")) as fh:
                rows = json.load(fh)["rows"]
            self.assertTrue(rows["dues_entries"] and rows["fund_transactions"], rows)

            # Night two: someone "fixed" a ledger row in place.
            with sqlite3.connect(snap) as c:
                c.execute("UPDATE dues_entries SET amount = amount - 10 "
                          "WHERE id = (SELECT MIN(id) FROM dues_entries)")
            r = await asyncio.to_thread(self._run, snap, state)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            with open(os.path.join(state, "last.json")) as fh:
                last = json.load(fh)
            self.assertEqual(last["status"], "FAIL")
            self.assertTrue(any("dues_entries" in s for s in last["sample"]), last)

            # /health turns that into a problem the watchdog alerts on.
            import backup_status
            with patch.dict(os.environ, {"AUDIT_STATE_DIR": state}):
                st = backup_status.audit_status()
            self.assertEqual((st["status"], st["label"]), ("FAIL", "FAIL(1)"))

            # A file that isn't a database: ERROR, not a silent pass.
            bad = os.path.join(tmp, "rollcall-bad.db")
            with open(bad, "w") as fh:
                fh.write("not a database")
            r = await asyncio.to_thread(self._run, bad, state)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            with open(os.path.join(state, "last.json")) as fh:
                self.assertEqual(json.load(fh)["status"], "ERROR")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
