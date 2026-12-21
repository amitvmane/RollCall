"""
UX walkthrough: read the product the way a member does, before a release.

Plays a realistic game night through the REAL bot (the functional test's
harness: real telebot routing, real handlers, a throwaway database), and
writes every message, edit and button a member would see to a transcript.
Tests say pass/fail; this shows the words. Read it top to bottom.

With --serve it then seeds a group with history, teams and a lineup, serves
the real web app from it on 127.0.0.1:<port>, and (with node + puppeteer
installed) saves phone-size screenshots of the group page: signed out, as a
member, the Stats tab and the Admin panel.

    python scripts/ux_walk.py                 # transcript → ux-walk/telegram.txt
    python scripts/ux_walk.py --serve         # + web server and screenshots
    make ux-walk                              # the same as --serve

Local / CI only. Never run it against a production database: it uses the
functional test's temp DB (DATABASE_URL is forced to a temp file here).
Note: the harness answers "yes" to every Telegram admin check, so every
signed-in person sees admin controls on the web page.
"""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# A throwaway database, whatever the environment says.
os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
os.environ.setdefault("HUMAN_CHECK", "off")
os.environ.setdefault("REST_API_RATE_LIMIT_MAX_REQUESTS", "5000")
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import functional_test as ft  # noqa: E402  (sets up the bot harness on import)
from functional_test import (  # noqa: E402
    feed, feed_cb, ALICE, BOB, CAROL, DAVE, EVE, FRANK, GINA, HANK,
)

# The harness's fake "is admin?" answer carries a MagicMock user; the web
# admin check stores its name, so give it real strings.
ft._fake_member.user.first_name = "Admin"
ft._fake_member.user.last_name = None
ft._fake_member.user.username = None

_lines: list = []


def _say(s: str = "") -> None:
    _lines.append(s)


def _show(label: str, out) -> None:
    _say(f"\n────── {label}")
    for name, args, kw in out:
        if name == "send_message":
            text = args[1] if len(args) > 1 else kw.get("text")
            _say(f"[new message]\n{text}")
        elif name == "edit_message_text":
            text = args[0] if args else kw.get("text")
            _say(f"[edited message]\n{text}")
        elif name in ("send_photo", "edit_message_media"):
            _say(f"[{'picture' if name == 'send_photo' else 'picture edited'}] {kw.get('caption') or ''}")
        elif name == "edit_message_reply_markup":
            _say("[buttons changed]")
        else:
            continue
        mk = kw.get("reply_markup")
        for row in getattr(mk, "keyboard", []) or []:
            _say("   [ " + " | ".join(b.text for b in row) + " ]")


async def _step(text: str, user, tap: bool = False) -> None:
    ft.bot_state._rate_limits.clear()
    ft._outbound.clear()
    out = await (feed_cb(text, user) if tap else feed(text, user))
    await ft._settle()
    out += [x for x in ft._outbound if x not in out]
    _show(f"{user[1]}: {'(taps) ' if tap else ''}{text}", out)
    if ft._errors:
        _say("   !! ERRORS LOGGED: " + "; ".join(ft.error_msgs()[:3]))


async def telegram_walk() -> None:
    """One evening: set up, votes, a full game with a waitlist, a second
    game alongside, teams and lineup, end with the ghost check, stats."""
    await _step("/start", ALICE)
    await _step("/src Sunday Football", ALICE)
    await _step("/location Central Park", ALICE)
    await _step("/event_fee 1200", ALICE)
    await _step("/set_limit 4", ALICE)
    for u in (BOB, CAROL, FRANK, GINA):
        await _step("/in", u)
    await _step("/out sick", DAVE)
    await _step("/maybe after 7", EVE)
    await _step("/in", HANK)                       # waitlisted
    await _step("/sif Raju", ALICE)                # waitlisted guest
    await _step("/out", CAROL)                     # Hank promoted
    await _step("/src Tuesday Badminton", ALICE)
    await _step("/in ::2", CAROL)
    await _step("/whos_in ::2", EVE)
    await _step("/in ::5", CAROL)                  # a mistake
    await _step("/teams on", ALICE)
    rc = ft.manager.get_rollcalls(ft.CHAT_ID)[0]
    await _step("/teams", BOB)
    await _step(f"tm:form:{rc.id}:2", BOB, tap=True)
    await _step("/sport football", ALICE)
    await _step("/lineup", CAROL)
    await _step("/erc played ::2", ALICE)
    await _step("/erc played", ALICE)
    await _step("/stats", BOB)
    await _step("/stats top", BOB)
    await _step("/recap", BOB)
    await _step("/history", BOB)
    await _step("/in", BOB)                        # nothing open


async def seed_web_group() -> dict:
    """History, then an open game with teams and a lineup, for the web page."""
    async def f(t, u):
        ft.bot_state._rate_limits.clear()
        await feed(t, u)
        await ft._settle()
    for title in ("Week 1", "Week 2", "Week 3"):
        await f(f"/src {title}", ALICE)
        for u in (BOB, CAROL, DAVE, EVE, FRANK):
            await f("/in", u)
        await f("/out busy", GINA)
        await f("/erc played", ALICE)
    await f("/src Sunday Football", ALICE)
    await f("/location Central Park, Mumbai", ALICE)
    await f("/event_fee 1200", ALICE)
    await f("/set_limit 10", ALICE)
    for u in (BOB, CAROL, DAVE, EVE, FRANK, GINA):
        await f("/in", u)
    await f("/maybe after 7", HANK)
    await f("/sif Raju", ALICE)
    await f("/teams on", ALICE)
    await f("/sport football", ALICE)
    rc = ft.manager.get_rollcalls(ft.CHAT_ID)[0]
    await feed_cb(f"tm:form:{rc.id}:2", BOB)
    await ft._settle()
    from services.web import get_group_web_token
    from api.identity import issue_identity_token
    return {"group": get_group_web_token(ft.CHAT_ID),
            "member": issue_identity_token(BOB[0]), "member_id": BOB[0], "member_name": BOB[1]}


async def main(args) -> int:
    os.makedirs(args.out, exist_ok=True)
    await telegram_walk()
    path = os.path.join(args.out, "telegram.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(_lines) + "\n")
    errors = sum(1 for line in _lines if line.startswith("   !! ERRORS"))
    print(f"Telegram transcript: {path} ({len(_lines)} lines, {errors} step(s) logged errors)")
    if not args.serve:
        return 1 if errors else 0

    os.environ["WEB_BASE_URL"] = f"http://127.0.0.1:{args.port}"
    seed = await seed_web_group()
    seed["url"] = f"http://127.0.0.1:{args.port}/web/group/{seed['group']}"
    with open(os.path.join(args.out, "seed.json"), "w") as fh:
        json.dump(seed, fh)
    import uvicorn
    from api.main import app
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.1)
    print(f"Web page: {seed['url']}")
    shots = os.path.join(ROOT, "scripts", "ux_shots.js")
    proc = await asyncio.create_subprocess_exec("node", shots, args.out, cwd=ROOT)
    rc = await proc.wait()
    if rc != 0:
        print("(screenshots skipped — needs node and `npm ci` for puppeteer)")
    if args.keep:
        print("Serving until Ctrl+C …")
        await task
    else:
        server.should_exit = True
        await task
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    ap.add_argument("--serve", action="store_true", help="also seed a web group, serve it and take screenshots")
    ap.add_argument("--keep", action="store_true", help="with --serve: keep serving after the screenshots")
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--out", default=os.path.join(ROOT, "ux-walk"))
    sys.exit(asyncio.run(main(ap.parse_args())))
