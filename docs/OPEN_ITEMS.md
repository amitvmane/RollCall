# RollCall — open items

The one maintained list of open work. Update it in the same commit as the
change that opens or closes an item (CLAUDE.md, "Open items"). Newest status
first; dates are when the status was last confirmed.

Legend: **you** = needs the owner (server, accounts, decisions) · **code** = can be built here.

## Now

| # | Item | Who | Status |
|---|------|-----|--------|
| 1 | **Rotate the production bot token.** It is in public git history (2026-11-09 audit). `IDENTITY_SECRET` set 30-11-2026, but logins can still be forged until the token is revoked, because verification still accepts the key derived from it. Either `/revoke` now (web sessions from before 30 Nov sign in once more) or wait until 30-12-2026 (no one signed out). Then update `TELEGRAM_TOKEN` and `make build`. | you | Open: secret set, token still live |
| 2 | **After the 11.2 deploy** (live 02-12-2026 11:30 IST; 11.1 live 30-11-2026; web files verified identical to `3e56e09` on 1 Dec): one real email sign-in from a phone, if SMTP is set (`SMTP_HOST`, `SMTP_FROM`, SPF/DKIM/DMARC on that domain); check `/health` from the bot. | you | Open |
| 3 | Install the Renovate GitHub app (config already in `renovate.json`). | you | Open |
| 4 | Run the server as non-root: `APP_UID`/`APP_GID=10001` in `.env` → `make fix-perms` → `make build`. | you | Open |
| 5 | Run `make watchdog-test` once on the server, to prove alerts reach you. | you | Open |
| 6 | Test web push on a real iPhone (installed app). | you | Open |

## Next

| # | Item | Who | Status |
|---|------|-----|--------|
| 7 | Hand `docs/API.md` to the first partner under a written agreement: issue their key with the partner, contact, agreement reference and their server IPs filled in (Integrations → *Agreement & limits*); watch "last used … from" and their webhook deliveries there. | you | Ready |
| 8 | ~~Old number-based REST paths~~ — removed 2026-12-02 (owner brought the 2027-03-01 sunset forward); they answer 410 with the by-id path. | — | Done |
| 9 | Optional, stronger human check: create a Cloudflare Turnstile widget, set `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY` and `HUMAN_CHECK=turnstile`. The default self-hosted proof of work needs nothing. | you | Optional |

## Later / parked by you

| Item | Status |
|------|--------|
| High availability (multiple live instances) — 3 code blockers: long-poll vs webhook, in-memory session dicts, no scheduler leader election. | Parked 2026-10-20 |
| Standing / advance votes (`/in_next <template>`, one-shot design settled). | Backlog, re-parked 2026-11-23 — don't build or re-pitch |
| Ground suggestions / booking monitoring (admin-driven grounds list first). | Parked 2026-11-17 |
| Late drops: a penalty ("teeth"). Late drops are recorded and shown since 738dfed, deliberately with no charge. | Watch the data first |
| Embeddable voting widget and SDK for other sites. | After #7 |
| `_ph()` placeholder helper is copied in ~15 modules; fold into one `db.ph()` when those files are next touched (not worth a churn-only change). | Refactor, low |

## Dropped — don't resurrect

- Discord adapter (dropped 2026-08-17; a future second platform would come in through principals, with app-issued ids).
- Reaction-based voting; `/myvote`; `/ping in|out` split; the old DB-merge cutover.

## Recently done

- 2026-12-09 — UX pass leftovers: typed /in, /out, /maybe and /sif, /sof, /smf announce in the same shape as a panel tap ("@bob (Bob) → IN for 'Sunday' (ID: 1)"; they said "is now IN!" without naming the rollcall); `/teams` before teams are made no longer repeats the IN count; web admin panel groups the cancel reason with its Cancel button under its own caption (it sat between End and Cancel). 4 functional scenarios; each fails on the old code.
- 2026-12-09 — UX pass, Telegram + web, walked as members and admins on a seeded group. Telegram: ending the last rollcall no longer posts an empty "IDs updated:" notice and re-posts the others (button path sent new panels — a ping); end summary drops empty OUT/MAYBE ("Nobody") and the "if paid, reach out…" line on fee-less games; `/whos_in|out|maybe|waiting` no stray space and the title on its own line with several open; plain error wording ("No rollcall is open right now — …/src", "Only an admin can do that.", "Add the person's name … e.g. /sif Raju"). Web: a signed-in visitor gets their own rate-limit bucket (signed identity token, no DB) — everyone behind one Wi-Fi/carrier NAT shared 60/min and a page load is ~15 calls; a 429 on the first load waits and retries instead of showing "Rate limit: 60 requests / 60s"; the "👁 N viewing" badge no longer overlaps Install/🔔/⚙ on phones (number only under 520px, hidden under 360px; the check's presence fixture had the wrong fields so it never showed); stats turnout dates read "9 Dec" not "12-09"; "Members" tile → "Players" and "#1 of 5 players" (it counts people who played). Functional (6), unit (3) and browser checks added; each fails on the old code.
- 2026-12-08 — Code-review follow-ups to the 12-07 fixes (minor, under 11.2): web sync — a dropdown left focused after a pick no longer stops it, while a field being retyped (empty, half-typed number, date/time) holds it off for 15s after the last key; a signed-out tap no longer pauses it. Sheets that stop being followed (a 4th sheet, or teams switched off by `/sport event` or the web toggle) lose their buttons and say why instead of looking live. `chat_outbox.debounce` never overlaps two picture redraws (re-runs once after). `/sport` refreshes sheets in the background. Vote-log prune: not in the first 15 min after boot, retried an hour after a failure.
- 2026-12-08 — Pre-deploy deep review of everything since the 11.2 deploy (5c111c3..HEAD: release notes post + What's new, live team sheets, web sync pause, make version, both review rounds). Fixed: a vote panel switched to ⚽ Teams could be dropped as the "oldest" sheet and stripped of its vote buttons and 🔙 Back (now never retired, and the last to be dropped); sheet refreshes after a vote run in the background so a vote's reply (Telegram or web) never waits on paced sheet edits. Verified clean: release post won't fire for this deploy (still 11.2, record exists), CAS + marker file, Telegram-groups-only targets; web sync/swipe/What's new wiring; sheet lifecycle on end/renumber/restart/48h-uneditable.
- 2026-12-07 — Review of everything since 11.1 (no correctness defects; 4 functional fixes): at most 3 team sheets followed per game and a `/lineup pic` re-uploaded once a burst of changes settles (`chat_outbox.debounce`), so arranging on the web can't crowd out vote panel updates; `/sport` and web sport/activity changes redraw sheets already in the chat; the web page's 30s sync pauses only after a real tap on the teams card or with text in a focused field (a finger scrolling past, or an empty field left focused, used to stop it); the 90-day vote-log prune runs on the first tick of each UTC day instead of needing a tick at exactly 03:05.
- 2026-12-07 — `make version`: what the bot container is running (version, commit, build time, Python) next to this checkout; exit 1 when the running commit isn't HEAD, so a deploy can be checked in one command.
- 2026-12-02 — Team sheets and lineups already in the chat are edited in place when teams change on the web (no new message, no ping); the web page no longer refreshes under someone arranging teams.
- 2026-12-02 — Release notes everywhere (services/release_notes.py): a new version is posted to every Telegram group automatically after it goes live — once, only when the version number rises (not on fixes to the live entry, restarts or rollbacks), owner gets a sent/failed summary; `RELEASE_ANNOUNCE=off` to stop it. Web page footer shows "RollCall vX · What's new" with the same notes. The first boot with this code records the live version without posting, so the first automatic post is the next version. (11.2's first prod deploy was that boot, on 07-12-2026, so 11.2 was never posted — owner's choice to leave it.)
- 2026-12-02 — Pre-deploy review of everything since 11.1 (3e56e09..16d76c4): a member removed by name (/delete_user Ravi or @ravi) showed as "(guest)" in the activity feed — now logged under their id and name (regression test). 11.2 changelog entry added (hockey/futsal/basketball, captains, batting order, activity card, fixes). Verified clean: vote log in the vote's own transaction (BIGINT ids, every status change goes through it, no-ops skipped), lineup JSON has one merging writer, owner usage route takes global tokens only, activity route gated like team edits, length caps don't touch scheduled opens of older templates, no client still calls a number REST path, front-end escaping and CSP wiring. Full suite + CI (Postgres, browser, pip-audit) green.
- 2026-12-02 — Activity feed shows every vote change (IN → OUT → IN), logged in the existing activity log (admin_actions, action_type 'vote'; hidden from /audit_log; pruned after 90 days). Basketball lineup: a court, 5 a side, PG/SG/SF/PF/C, on the web and in the picture.
- 2026-12-02 — Every client-sent text field length-capped (ratchet test); number-based REST rollcall paths removed (410 naming the by-id path); owner-only all-groups app usage on the web home screen; hockey and futsal lineups, captain / vice-captain for every sport, cricket batting order; members-only recent activity card on the group page (from existing tables).
- 2026-12-01 — Whole-repo review: /buzz custom text escaped (an underscore made Telegram refuse the buzz); title/location/fee capped at 200/300/100 chars on every surface (a pasted essay made every panel post fail); bad stored timezone falls back instead of breaking the panel; background tasks kept alive until done (utils/tasks.spawn); Nominatim calls spaced under concurrency; API bodies over 256 KB refused (413). Verified clean: route auth, SQL, HTML/Markdown escaping, callback chat scoping, chat locks on vote paths, outbound fetch hosts.
- 2026-12-01 — App usage stats are app-owner only (config.ADMINS): web Stats page shows them only to the owner, /group_health only when the owner runs it; group admins and members no longer see them.
- 2026-11-30 — Deployed as 11.1 (3e56e09). Same day: one-time "not set yet" note when a rollcall opens without time/place/fee (every open path, ratchet test); web Add someone (guest / +1) beside the vote buttons with names used before and a guest tag; keeper badge on the pitch and 🧤 for the cricket WK; app usage per group (Mini App / browser / installed app, unique people, web vote share) on web Stats, /group_health and owner /health; /weather reads Google Maps links; one details block per rollcall view; team counts. Review fixes: heartbeat cost, no-op votes uncounted, maps link depth cap, IME-safe Enter.
- 2026-11-27 — Pre-release review (5b185d2): SMTP TLS now verifies the server certificate; mail has Date/Message-ID; queued mail skips an address the account moved away from; handlers that had no error handling (/start, /help, /rollcalls, /templates, Telegram sign-in) always answer, with a ratchet test; 84 traceback-less error logs → logging.exception; sign-in prompts mention email; /start explains how to begin; new app icon + Android notification badge.
- 2026-11-27 — Lineup: `/sport football` draws 2 teams on a pitch (players per side from the IN count, a formation per team, drag-and-drop on the web, publish as picture or text, `/lineup`, partner `GET …/lineup` + `lineup.published` webhook); `/sport cricket` gives each player a role (WK/BAT/AR/BOWL) instead. `/buzz` skips members added with `/sif @username` or a merged name (27c2711); numbered team sheets.
- 2026-11-26 — Review (security / function / UX / API): every app key now dies with its issuer's admin standing (was admin-scope only); app-key votes only for current members, under the group's name for them; signed-out or deleted email sessions can't be merged; deleting an account revokes the API keys it issued; only owners switch a webhook back on; a multi-line title no longer breaks a notification email, and unsubscribing stops mail already queued. People without Telegram: membership card (join / waiting / not approved), leave a group, admins remove members, admins notified of join requests; removed/left members no longer count as members. Partner API: agreement fields + IP allowlist on keys, rotation with a 7-day overlap, 14/3-day expiry reminders, `/gentoken` tokens listed and revocable, request ids, rate-limit headers, one error shape, `Idempotency-Key`, key-expiry header; `docs/API.md` rewritten (issuance, lifecycle, obligations, versioning, how future booking APIs will look). Onboarding: landing page has a no-Telegram way in, first-visit welcome, sign-in resumes "create group", 🔗 Invite people, web-first "create your own group". `/weblink` and `/gentoken` help updated.

- 2026-11-26 — Email-only people: notification emails (waitlist, reminders, dues, new games; only when web push is off by default; capped, de-duplicated, retried, one-click unsubscribe) and an Account page (change email, sign out everywhere, delete account).
- 2026-11-26 — Changelog split: 11.0 entry restored to what's live; 25–26 Nov work is 11.1.
- 2026-11-26 — `repeat=` (on /src and /repeat) no longer overwrites a same-named template — it used to rewrite the group's own template's location/fee/limit/title and move its schedule. Checked: `/location` only ever changes the ongoing rollcall.
- 2026-11-25 — Human check (CAPTCHA) on guest votes and sign-in emails: self-hosted proof of work by default, Cloudflare Turnstile optional; 12-hour pass capped at 30 actions. API guide served at `/help/api`, linked from `/help` (🔌), the Integrations panel and the bot's `/help` (`/help api`).
- 2026-11-25 — Review fixes: app keys vote for members only (no guest adds, no invented ids); webhooks owner-only; buzz mute counts buzzes, not rollcalls; merge re-checks groups after locking; webhook send tasks kept referenced.

- 2026-11-25 — Partner API: app keys (Integrations; admin scope owners-only; may vote for members), signed webhooks with retries/backoff/auto-off and private-address refusal at connect time, `docs/API.md` v1.
- 2026-11-25 — Merge from an email session (sign in with Telegram on the same device → offered), owner merge tool (email-only accounts whose history is only in that group).
- 2026-11-25 — Sign-in email limits: 10/hour per visitor, 200/hour per deployment, on top of 3 per address per 15 min.
- 2026-11-25 — "API hits": Telegram updates + REST requests per hour (`api_hits`, flushed each minute, 90-day retention); busiest hour on `/health`.
- 2026-11-25 — Buzz mute: members who ignore N buzzes in a row (default 3) are skipped by /buzz, auto-buzz and reminders; any vote brings them back. `/buzz_mute`, `/buzz_unmute`, web settings. Fixed /buzz saying "no known members" when everyone had voted.

- 2026-11-25 — REST rollcalls by permanent id: every rollcall route has a `/rollcalls/by-id/{rollcall_id}/…` twin, re-finds the rollcall by id inside the chat lock; number paths kept, deprecated, same errors as before. `settings/location|fee|when|reminder` now take the chat lock. Ratchet: `tests/test_rest_rollcall_ids.py`.
- 2026-11-25 — Account merge (email-only → Telegram), link-hijack fix, join approval, quiet logs for web-only groups, guest dues alerts (2155733).
- 2026-11-25 — Local id space, email sign-in, link email to Telegram, web-only groups (fc87511).
- 2026-11-25 — Guest web push: waitlist promotion, vote reminders (5502907); vote card waitlist/namesake fixes (44bd535).
- 2026-11-25 — Upgrade rehearsal: a DB built with the pre-11.0 code, opened with today's code — every stat, balance, page and open list identical.
