# RollCall — Claude Code Instructions

## Open items

`docs/OPEN_ITEMS.md` is the one maintained list of open work. When a change
opens, closes or re-scopes an item, update that file in the same commit —
move finished items to "Recently done" with the date and commit.

## Command registry rule

`rollCall/commands_registry.py` is the **single source of truth** for every bot command. It feeds:
- `register_commands()` in `rollCall/runner.py` (drives the Telegram BotCommand menu, user-scope vs admin-scope)
- `help_commands()` in `rollCall/handlers/core.py` (drives `/help`, `/help admin`, and `/help <name>` detail view)

Whenever a bot command is **added, renamed, or removed**:
1. Edit only `commands_registry.py` — add/modify/remove the entry in the `COMMANDS` list with all eight fields (`name`, `aliases`, `scope`, `category`, `args`, `sample`, `summary`, `details`). Optional ninth field `menu: False` makes a command typed-only: out of the Telegram menu (capped at 100 — the admin menu is full), still in `/help` and still working when typed.
2. Make sure the actual handler function exists and uses the same command name (and aliases) in its `@bot.message_handler(...)` decorator.

The menu and `/help` re-render automatically — no other files to keep in sync.

## Error replies

Handlers should raise the custom exception classes from `exceptions.py` for curated user-facing messages (rollCallNotStarted, insufficientPermissions, parameterMissing, incorrectParameter, etc.) — `bot_state.reply_error()` passes those through verbatim. For anything else, let it propagate; `reply_error` logs the full traceback and sends a generic safe message so internal errors don't leak into the chat.

Do not use `await bot.send_message(cid, str(e))` for caught exceptions — use `await reply_error(message_or_cid, e)`.

Every handler must answer even when it fails: wrap its body in try/except → `reply_error`, or decorate it with `@guarded` (bot_state) under the `@bot.message_handler` lines. `tests/test_handlers_never_silent.py` fails on a handler that does neither.

## REST: name rollcalls by id

A rollcall's display number (#1, #2…) shifts when an earlier one ends; its
`id` never does. Every REST route about one rollcall is registered with
`api/rollcall_ref.by_id(...)` on `/rollcalls/by-id/{rollcall_id}/…` and takes
`ref: RcRef = Depends(rollcall_ref)` (after the token dependency, so an
unauthenticated caller can't probe which ids exist). The number paths were
removed on 2026-12-02; `number_path_gone` in `api/main.py` answers them with
410 naming the by-id path. Inside the chat lock, use `ref.index_now()`
(re-finds by id). `tests/test_rest_rollcall_ids.py` fails on a number route.

## Partner API keys and gateway

App keys (`services/partner_api.py`, Admin → Integrations) are issued like a
bank's partner credentials: partner, contact, agreement reference, optional IP
allowlist (enforced in `api/auth`), 1–730 day expiry with reminders at 14 and
3 days (`notify_expiring`, daily), rotation with a 7-day overlap. **Every app
key — any scope — is re-checked against its issuer's admin standing** (a vote
key votes for anyone, an admin's power). App-key votes are for *current*
members only, under the group's name for them. `/gentoken` tokens are listed
and revocable there too.

`api/partner_gateway.py` gives every `/api/` call `X-Request-Id` and every
error `{error, detail, request_id}` (the HTTPException/validation handlers in
`api/main.py` — keep `detail` as it was, the web page reads it), and replays
`Idempotency-Key` writes under `/api/v1/chats/` for 24h (`api_idempotency`).
`api/rate_limit.py` adds `X-RateLimit-*` and counts per-key usage
(`services/api_usage.py`: memory → `api_key_usage` each minute, app keys and
/gentoken tokens only, 90 days) for the Integrations → Usage dashboard,
`/api_usage` and a key's own `GET /chats/{chat_id}/usage`. Readers are always
scoped to one chat; a partner sees only its own key. Public contract: `docs/API.md`.

## Lineup (teams on a pitch / by role)

`services/lineup.py` sits on top of `services/teams.py` (same sheet, lock and
publish rules) when `chats.sport` is set and a game has 2–4 teams (2: one
pitch, `layout: faceoff`; 3–4: a half-pitch each, `layout: boards`). What a
group does — event (teams off) / game / football / cricket — is
`lineup.activity()`, stored as the existing `teams_enabled` + `sport`.
Football (`kind: pitch`): `rollcall_teams.position` = `"<line>:<index>"`,
NULL = sub; `rollcalls.lineup` JSON holds players per side (default the IN
list split by the team count, 4–11) and each team's formation (presets in `FORMATIONS`). Cricket
(`kind: roles`): the same column holds WK/BAT/AR/BOWL, never guessed. A team
move makes a player a sub, a swap trades spots; teams are auto-placed when
made (`autofill_new_teams`) or when the sport is set. `pitch_xy` and app.js
`_lineupXY` must stay the same numbers (picture = page). Publish posts text or
a Pillow picture (`publish_content`, outside the lock) and emits the
`lineup.published` webhook; partners read `GET …/by-id/{id}/lineup` (by id
only — new routes never get a number path).
Sheets already in the chat (panel's ⚽ Teams view, `/teams`, `/lineup [pic]`)
are followed in `handlers/teams._live` and EDITED in place by `refresh_sheets`
after any change — web route, a sheet's buttons, `_update_panel` (votes) —
never re-sent, so nobody is pinged. Published posts and open swap pickers are
never edited. Call it outside the chat lock.

## Team versions and the team log

`teams.publish` saves the published sheet (rows with pitch spots, team
count, lineup JSON) in `rollcall_team_versions`; a republish posts what
changed since the previous version (`teams.changes`, `published_note` — also
under lineup posts). `teams.restore` puts one back for anyone who may edit,
while unlocked, then reconciles with the IN list (vacancy rule). Kept small:
`db.TEAM_VERSIONS_KEPT` (5) per rollcall, `clear_versions` (admin), deleted in
`db.end_rollcall`; numbers come from `rollcalls.team_version_seq` (never
re-issued after a clear). The restore preview (`teams.versions`) reconciles
the saved sheet with today's IN list, exactly as `restore` will, and counts
spots/roles/formation/captains/batting order as changes. Logged as
`admin_actions` rows (`action_type 'teams'`, Recent activity; pruned with
votes after 90 days, hidden from the admin audit log): the teams.py
mutations (each takes `actor_id`, keyword, required) and the web route's
lineup side/formation/captain/fill/clear. Single drags and batting-order
taps are not logged — a restore puts them back.

## Late arrivals (post-game review)

After `/erc` (ghost tracking on, no dues) the prompt "📋 Anyone late or a
no-show?" opens the review: each IN player's name button marks a no-show (👻,
`ghost_tog_`) and the ⏰ beside it marks them late (`ghost_late_` /
`ghost_latep_`) — on time is the default, the two exclude each other. One row
per late player per game in `late_arrivals` (`services/late_arrivals.py`,
who_key `u<id>`/`p<lower name>`), read by `identity_stats` (`late_arrivals`),
`/stats`, the web Stats card and the reviews. Dues groups mark lateness with
the penalty panel's late tiers, which write the same record. The web review
(`/ghost/review`) takes `late_user_ids` / `late_proxy_names`. Done (Telegram
or web) posts the tag message as the caption of ONE GIF, picked at random
from the bot owner's single list (`services/tag_gifs` — the same list for
late players and no-shows, owner's choice; none switched on → text). The
owner manages it with `/gifs` (private chat; sending the bot a GIF adds it)
and on the web home page; stored as one JSON value,
`system_config["tag_gifs"]`, defaulting to `late_arrivals.LATE_GIFS`
(checked by `LIVE_GIF_CHECK=1 pytest tests/test_late_gifs_live.py`). A link is added only after
Telegram shows it to the owner; a failed GIF falls back to text; a fix edits
the caption — (on for every group; `/late_tags off` or the web
toggle sets `chats.late_tags_off`; HTML; never in shh; nothing when nobody was
late or a no-show) — nothing before Done. For a day after Done (no notice, the
button just stops working) the summary's
"✏️ Fix late marks" (`latefix_*`) corrects late marks and EDITS the tag post;
no-show marks stay final (Done already applied the counters). The web route
and the Telegram review only accept IN players, never a no-show. Distinct
from "late drops" (switched to OUT near game time).

## Partner webhooks

`services/webhooks.py` is fed by hooks in the db.py writers every surface uses
(`create_rollcall`, `end_rollcall`, `add_or_update_user`, `add_or_update_proxy_user`,
`delete_user_by_*`, `add_dues_entry`). `db._webhook` QUEUES the event and
`_cursor` flushes it only after the outermost block commits (dropped on
rollback) — never emit from inside an open write. Delivery is async with
retries from the minute tick; URLs are https and the resolver refuses private
addresses at connect time. Public contract: `docs/API.md` (v1 — add fields,
never remove or rename).

## Chat mutations

Anything that mutates a chat's rollcall state (votes, proxy adds, set_limit, end_rollcall) should run inside `async with manager.get_chat_write_lock(cid):` to serialize with concurrent operations like /erc and template auto-close. Re-fetch the rollcall *inside* the lock since /erc may have removed it while you were waiting.

Change lists inside `with rc.all_or_nothing():` (models.py): if the write
fails, memory goes back to what the database holds. A posted panel is recorded
with `lifecycle.record_panel(cid, n, rc, msg_id, drawn=(text, markup))` only —
it files the message under the number the rollcall has *now*. A rollcall's
number is looked up again after every await (`find_rollcall_index`).

A close or cancel from any surface: `_close_panel_bookkeeping` under the lock,
then `_post_end_cleanup` / `_post_cancel_cleanup` (web and REST through
`telegram_mirror.after_close`). Later games get one renumber notice and their
panels redrawn, never their lists posted again. A web or REST change to who is
on a list is announced (`send_roster_change`, `send_promotion_notification`).
A list's order is `db._POS_COL`, one column per status (MAYBE uses `out_pos`).
After a change is saved a failed send is never an error reply: `best_effort`,
or `handlers.dues._post_saved` for money. Two random seasons play all of this
through the real handlers and routes: `VOTE_SEEDS=300` / `DUES_TAP_SEEDS=100 pytest
integration_tests/test_voting_random_season_2026_12_29.py` /
`test_dues_buttons_random_2026_12_29.py` after touching votes or dues.

## Smoke test (real-import boot check)

`scripts/smoke_test.py` runs the production import chain against the **real** pinned dependencies — no test mocks. It compiles every module under `rollCall/`, constructs `AsyncTeleBot`, verifies the member-tracking middleware installs, imports the full handlers package, and confirms `runner.py` loads. Run it locally before pushing any dep bump or any change to `bot_state.py` / `runner.py`:

```bash
python scripts/smoke_test.py
```

CI runs the same script as the `Smoke (real-import boot check)` job. Unit tests can't catch signature mismatches (telebot is mocked in `conftest.py`), so this layer is the one that surfaces issues like the v7.8 `use_class_middlewares=True` crash.

## Postgres is tested weekly

Pushes are checked on SQLite only; `.github/workflows/postgres.yml` runs the
suites on Postgres every Monday (02:00 IST). After changing SQL in `db.py`, run
it by hand: `gh workflow run postgres.yml`.

## Telegram rate limits (burst safety)

Telegram throttles a bot to ~1 message/sec per chat (all messages, whatever
command sent them) and answers 429 beyond that — e.g. ten scheduled commands
firing at 9:01. `chat_outbox.install_request_pacing` (installed in
`bot_state`) wraps telebot's single `_process_request`, so EVERY chat-posting
call — any command, background job, web action — waits out a 429 in order
instead of being lost. Nothing to do per call site; new code is covered.

Two rules that follow:
- **Never send to Telegram inside `async with manager.get_chat_write_lock(...)`.**
  A paced send can wait up to a minute, and every vote in that chat queues on
  the same lock. Change state under the lock, announce after it — see
  `_close_panel_bookkeeping`. Enforced by `tests/test_no_send_under_chat_lock.py`.
- Panel refreshes go through `_update_panel` (coalesces overlapping redraws).

Text above inline buttons is brought to one width there too
(`chat_outbox.steady_width`), so a tap doesn't resize the message. On a screen
people tap repeatedly, rows and columns stay put: change a label, don't add or
drop a row.

`reply_error` never tells a user "something went wrong" for a 429 — the
command already did its work. Covered by `phase_vote_burst` and
`phase_mixed_command_burst` in `scripts/functional_test.py` (fake clock +
fake Telegram at the HTTP layer) and the smoke test (pacing installed on the
real telebot).

## Web front-end wiring (CSP)

The CSP refuses inline script (`api/security_headers.py`). Never write an
inline `onclick=`/`onchange=` attribute or an inline `<script>` block — it
renders and then silently does nothing. Declare handlers instead:
`data-on-click="fnName" data-args="${rcArgs(a, b)}"` (static HTML: a literal
JSON array). `/shared/actions.js` dispatches them; the function must be a
top-level `function` or `window.x =` (a `const` is not on `window`), and
built-ins are refused. `scripts/web_ui_check.py` and `web_layout_check.js`
(which serves the real CSP) fail on violations.

In app.js a reply carrying one rollcall goes through `_rollcallChanged(updated)`
and fresh group data through `_adoptGroupData(d)` — both match by
`rollcall_id`; never write to `rollcalls[activeTabIdx]`.

## "New version ready" in the open app

A phone keeps an installed app in memory for days. The page carries its own
version (`<meta name="app-build">`, a hash of its HTML and asset stamps,
`api/asset_version.app_build`) and compares it with `GET /web/app-build` when it
comes back to the screen and every 10 minutes; if they differ it offers
"Update now" (a reload in place; the shortcut stays). A server-only deploy
doesn't change it. Never reload by itself: somebody may be typing. `sw.js`
keeps the offline page in step with the code.

## Release notes (version.json → every surface)

`services/release_notes.py` is the one reader of `version.json`'s live
(`DeployedOnProd: "Y"`) entry: `/version`, the web footer's "What's new"
(`GET /web/release`, public) and the post to every Telegram group after a
deploy. That post goes out once, when the live **version number rises**,
recorded BEFORE sending in two places — `system_config.release_announced_version`
by compare-and-set (one winner across processes) and `RELEASE_MARK_FILE` in the
data folder (a restored older DB can't re-post); the higher one wins. Chat ids
are de-duplicated; sends retry only after a 429 (not posted). Tests:
`integration_tests/test_release_notes.py::TestNeverTwice`. Amending the live entry, a restart or a
rollback posts nothing; the first boot with no record only records. So: a
fix amends the live entry, and a new version gets a new entry.

## Numbers people see: from history, checked on real data

Every stat is counted from game rows, never from the `user_stats` /
`proxy_stats` counters (they began mid-2026; reading one showed "Played 53,
Voted in 43" in prod). `tests/test_no_counter_reads.py` fails on a new read;
the only one shown is waitlist promotions (`db.get_waitlist_promotions`).
A person with several names (a member plus merged guest names) counts each
game once (`db.get_person_game_breakdown`) — two of their names on one game
is still one game; list slots ("Total IN slots") still count rows.

Fresh test data can't show this kind of bug — a counter and history always
agree on it. So the rules that must hold for ANY group live in
`rollCall/data_audit.py` (stats agree across /stats, leaderboard, portal and a
recount; balances = ledger; closures add up; nobody waits while a spot is
free; team sheet = IN list; a local-admin group has an owner; append-only
ledger rows unchanged since last night) and run in three places:
- nightly, after each snapshot, in the db-backup sidecar
  (`scripts/data_audit.py --state-dir`) → `/health` `audit=` → watchdog DM;
  `make data-audit` for the full list; after a restore or merge someone has
  checked, `make data-audit-accept` makes today's ledger the baseline. The
  owner check reads the raw copy BEFORE `init_db` (its boot repair would
  promote an owner on the copy and hide the fault);
- in CI on a database aged like prod (`integration_tests/test_data_audit_legacy.py`
  — counters wiped, merged guests, no-shows, waitlist, renumbering, money);
- before a deploy: `make deploy` = `make deploy-diff` (every number each group
  sees, running commit vs checkout, on the newest backup) → ask → build.
A new invariant goes in `data_audit.py` with a "break it, it bites" test.

The leaderboard is cached until the next commit (`db.write_seq`, which only
moves when rows really changed); readers get copies.

## Web and Telegram show the same data (ALL of it)

Both read the same data (one process); what drifts is what is already on
screen. Two mechanisms, one per direction:
- **Web page:** `/presence` (polled every 20 s) carries
  `services/sync.chat_rev` — open lists in memory + one query per table the
  group's pages show, cached until the next commit (`db.write_seq`, counted
  on every connection). A new rev re-runs `_syncPage` (group, admin cards,
  dues/settle, open admin section, recap) — never mid-typing/drag, not for
  60 s after a form was touched. EVERY table is in `sync.SHOWN` or
  `sync.NOT_SHOWN` (with why); `test_everything_in_sync.py` fails on a new
  table in neither. Leave out columns that change without anything visible
  changing (sent-stamps, last_seen), or every page reloads for nothing.
- **Telegram:** `live_sync.py` (every 5 s) redraws the panel when its text or
  buttons differ from what it last showed (`lifecycle._panel_drawn`, memory
  only), and — when the chat's rev moved — team sheets, "Who still owes"
  (`payment_panel.sync_panels`), penalty panels (`penalty_panel.sync_panels`:
  applied counts and locks come from the ledger, closed once the game is
  settled) and no-show review prompts (`ghost._review_msgs`, closed when the
  game was reviewed elsewhere; a prompt that finishes the review untracks
  itself first). Edits only, only what changed; a penalty tier, a history
  or a question left open is not touched. Command replies (/stats …) are answers at a moment.
Web/API list changes still mirror at once with `mirror_panel_to_telegram(...,
rollcall_id=…)`; web replies are built by id (`api/routes/web._rollcall_now`).
A new live Telegram message must record what it drew and join live_sync.

## Guest names: capitals never make a different guest

A guest (`/sif` name, web guest vote, API) is one person however it's
capitalised. Typing a name takes the group's spelling
(`services/proxy._known_spelling`: on this list, else as typed if the group
used it, else the most used variant; spaces collapsed), so "/sif mohan" with
"Mohan" listed is Mohan, not a second entry. History already written in two
spellings is read as one: games/streaks (`get_person_game_breakdown`),
no-shows (`db._guest_ghost_rows` — increment/forgive/clear hit the folded
rows), removal by name, totals, the review. Any new query on a guest name
matches any capitals. Members are matched by id or @username, never by a
typed first name. Announce a proxy vote with the result's `display_name` (the
recorded name), never the typed text ("@bob" pings Bob). Taking a guest off a list keeps their no-show record. The
audit compares each person's no-shows on /stats with the 👻 board.

Nobody new joins a list under a name someone there has, unless a username tells
them apart: `services/common.require_own_name` (`nameTaken`, 409), called by
every vote and guest path before anything changes. A guest needs another name; a
member without a username must set one or be renamed; whoever is listed already
may change their answer. What people read is a label, never what is matched or
stored as the name: on a list `label_namesakes` ("Amit (amit_k)"), in anything
about money `dues.name_of` / `dues.collector_label` (`utils/names.person_label`,
over the whole group, so the same person reads the same everywhere). A typed
name that fits two people moves no money (`_resolve_member`).

No-shows sit under every name a person has: clear and forgive go through
`services/ghost` (`_person_resolver`), never straight to `db.*_ghost_count`.

## Renaming people

`services/rename.rename` is the only way (`/rename`, web Admin → Rename
people). A member's `chat_members.first_name` is ALWAYS the name to show;
`custom_name` marks an admin's rename and `tg_name` keeps the account's own.
`db.upsert_chat_member` never overwrites a custom name and returns the shown
one; the member middleware puts it on `from_user`, and `services/voting` applies
it to every vote. A guest rename is an `identity_links` row with `renamed = 1`
(history is not rewritten; only open rollcalls are re-filed), and typing the old
name means the new one. A new table that stores a copy of a member's name joins
`db.set_member_name` — never `dues_entries`. When one guest name is two people,
`rename.split` (`/split`, web Rename people → Two people?) re-files the picked
games — the only rewrite of a past game's guest name; dues move as opposite
rows. A new per-game table keyed on a guest's name joins it.
A stand-in ("+1", `is_stand_in`) is a different person each game: renaming it
names one game's guest and leaves no link.

## Links from Telegram to the web page

`lifecycle._group_web_url(cid, rc_id, go="teams")` builds them: a button about
one game carries its id, one about teams also `go=teams`. app.js `_arrival`
reads both once and drops them from the address.

## When a schedule opens next

`services/templates.next_open(t, tz)` is the only answer (the scheduler's own
rule, group timezone; every recurrence). Surfaces show its `next_open_at`; the
page never works out a date from a weekday. Times stored in
`scheduled_rollcalls` go through `templates.utc_iso` — they are compared as text.

## Yearly and monthly reviews

`services/review.py` is the one counter behind the 1 Jan year-in-review post,
the 1st-of-month card, `/summary`, `/stats year|month` and the web Stats
tab's Reviews. Each game counts once per PERSON (merged names folded, the
leaderboard's fold), is filed by the local day it was PLAYED
(`game_day`: set time, else opened, else closed — never just the close
time), cancelled games excluded, played = IN and not marked absent. A group
whose games start mid-period is reviewed from that day and says so; late
drops say from when they were recorded. `periodic_jobs._monthly_digests`
posts on the 1st from 09:00 (catches up to the 3rd), the yearly review right
after December's card, both stamped before sending, skipped in shh mode;
`_review_merge_nudges` names unmerged look-alike guest names from 20 Dec.
The nightly audit checks the review's all-time count against the
leaderboard person by person, and the functional stats season checks it
against an independent ledger.

## Logging

Prefer `logging.exception("context")` inside `except` blocks — it captures the traceback automatically. Do not use `traceback.format_exc()` interpolation. The bot supports `STRUCTURED_LOGS=true` to emit one-line JSON to stdout for log aggregators, and `SENTRY_DSN=...` (with `sentry-sdk` installed as an optional dep) for error reporting.

## Settling a game (Telegram and web)

Both surfaces settle ONE game named by its id, through the same service
functions in `services/dues.py`: `game_preview` / `unsettled_games` (what a
settle card shows), `set_game_fee` (an ended game with no fee — /ef only
reaches open rollcalls), `charge_tier` (penalties; a late tier also writes
the late-arrival record), `set_collector(rollcall_id=…)`, then
`close_game(target_rollcall_id=…)`. The web never ends an open rollcall from
the dues card. Where a member pays is `pay_to` (collector of the latest game
they played, else the group handle). `/dues` is the hub (next section); most dues commands
are typed-only. After a settle — Telegram or web, one
`handlers.dues._finish_settle_dues` — the settle reminder is unpinned and ONE
message is posted: the sums (`dues.closed_text`, from the closure row) with the
"Who still owes" list under them (`payment_panel`, `session.game`; admins and
past collectors mark payments there). Everyone has "I've paid" (own balance
only, asks once), "What I owe" and "Show QR code" (`duespay:*`, pop-up
answers); the picture is under Settled games. Settling the next game cuts the
older post down to its sums. A panel a restart forgot is rebuilt from its
buttons (`_rebuild`). The web sends the share it showed (`per_head`): 409 if it
changed. Penalties are filed under their game
(`charge_tier` passes `rollcall_id`; a game reversal leaves them standing).
The no-show penalty is also the no-show while the game's review is open, on
both surfaces; `services/ghost.recorded(rollcall_id)` is who already is one —
marking never counts them twice, forgiving never forgives them (every
`forgive_attendees` call passes the game id), the review shows them ticked
and locked, and a no-show is never also late.
The penalty list holds who was IN, plus who was charged or added by hand
(`dues.penalty_addable`).
What a game still charges is `dues.standing_penalties` (net per person and
tier); `dues.drop_penalty` is the only way one comes off — opposite dues and
fund rows, plus the late mark, and the no-show while its review is open.
A recorded payment always says who got it, a line for each: the collector, or
"Treasury Fund Balance" (`dues.FUND`, the one name for the fund; the ledger's
memos keep "to the fund"). `dues.receivers` splits what is owed by who it is
for, also when collector and fund share one UPI address: use it for recording,
`payees` (one address, one payee) for how to pay.
An old balance can be owed to one person (`import_dues(pay_to=…)`): its rows and
payments start with the key `payto:<uid or empty>:<UPI>:<name>:` (`_memo` reads
it; show a memo only through `entry_text`/`memo_text`), and `payees` gives that
part to them, at their own UPI. Someone outside the group is a `receiver_uid`
like `x1a2b…` (a string); None is always the fund.
Their own balance doesn't change.
Payments go through `payment_panel.post_payment` on every surface: one silent
message per chat, edited for 12 h; if it can't be edited a new one is sent.
A game's penalties are one silent post too (`penalty_panel.post_penalties`).

## Someone else played

`services/players.py` puts someone who came along without voting on an ended,
unsettled game's IN list (Telegram `handlers/players.py`, web `POST
…/dues/game/{id}/player`), so the split, fines, collector and stats follow by
themselves. Who was added, and the list they were on before, is in
`system_config played:<rollcall id>`; `remove` undoes only those people, only
before settling. After settling it is `dues.add_adhoc`: charged like the
others, whose share doesn't change, and on the list too (`also_played`).
On the penalty screen "➕ Someone else" offers Played (the default: shares the
cost, no penalty), Played + fine (not for a no-show penalty) and Fine only
(`penalty_addable`: no game share, never a late arrival). A typed name is taken
only as a reply to the bot's question.

A settled game's post is about that game: `dues.by_game` (what someone owes per
game) and `payees_for(game, past)` split `payees`, and `mark_paid(game=…,
past=…)` pays that part first. A payment of a fine names its game and starts
with the memo `_FINE`. The parts always add up to the balance (nightly audit).
Untitled games are shown with `dues.game_name`, never "<Empty>".
`/set_upi X all` and the web's "Use it for games already settled too" move them.
"I've paid" on every surface is `my_dues.record(shown=…)`: the amount on screen
is checked again under the lock, so a payment is never put on another game. A
QR route refuses (409) when the page's amount and payee no longer match.
`game_on` tells games of one name and day apart (their time, else "(2)").
`chat_outbox.answer_tap` answers every button tap: at most 5 s, never raises.

## Dues game by game: one service, every surface

`services/my_dues.py` is what the group's post, the private chat
(`handlers/my_dues.py`) and the web/API (`/dues/my`, `/dues/self-paid`,
`/dues/qr`, `/dues/by-game`) all call: `groups`, `games`, `owed`, `record`
(the only "I've paid" for one game, with every refusal), `who_owes`, `by_game`
(who still owes per game, fees and penalties apart; the web's To do → By game).
An admin's payment for one game sends `game` + `shown` (what the page said):
if that changed, `staleAmount`, so it never lands on another game. The page gets
the list inside `/dues/summary` (`games`, each person with `to`), and after a
payment reloads only that: a person has 60 requests a minute. A handler or route parses,
calls it and draws; it never works out an amount or decides who may pay. A new
surface calls the same functions. A stale amount is `staleAmount` (409).

Every settled game pays its OWN address, never the latest one:
`dues.game_addresses(chat, closure)` = its collector's, else `group_upi` (the
group's address it was settled with, written by `set_upi` when the group moves
on), else the group's. `/set_upi x@bank all` moves settled games too. Never call
`pay_addresses(chat)` for a settled game. The fines address is the group's
current one for all games.

Past dues (`duespay`/`pay_game:{live game}:{past game}`) opens a past game in
the same message, goes back by itself after 5 minutes, and a restart finds it
from the buttons. In a private chat `/my_dues` or `/start dues` shows every
group; `my_dues.tell_payer` writes privately about a payment only to people who
opened that once (`system_config dues_dm:<uid>`; a bot can't write first).

Markdown escapes inside *bold*, _italic_ or `code` are shown by Telegram, so
`chat_outbox` takes them out of every message (`text.shown_markdown`). Go on
using `esc_md` for every name, also inside bold.

## Credits and reminders

Recording or waiving more than someone owes is refused (`duesTooMuch`, 409)
unless `allow_extra` (`/mark_paid X 300 extra`, "Record anyway", a second
Confirm on the web): it was nearly always one payment entered twice. A balance
below zero is "in credit" on every surface, always with why
(`dues.credit_reason`), never left out of a list. `dues.pay_back` records money
returned (at most the credit; the collector's `received` rows follow).
A payment button records the amount it shows: what Telegram says was on screen
is compared with today's (`_labels`); if it differs it redraws and records
nothing. A restart alone refuses nothing. The live settled-game post is kept in
`system_config dues_post:<chat>` (`restore_posts`), so web changes reach it after
a deploy; deleted, it is posted again at the next change.
`integration_tests/test_dues_random_season_2026_12_27.py` runs random seasons of
money actions, books checked after each (`DUES_SEEDS=150` for a long run).

Every dues reminder — weekly, `/remind_dues`, `/dues`, web — is
`handlers.dues.send_dues_reminder`: one group post tagging each person once
under who they pay, no private messages; push/email only for people a tag can't
reach. Not twice in `REMIND_GAP_HOURS` (12), and the Sunday one is skipped
within 48 h of any other (`system_config dues_reminded:<chat>`). Dues switched
on for the first time comes with the Sunday reminder on. The last reminder is
live (`sync_reminder`, from `live_sync`; `system_config dues_reminder_post:<chat>`):
whoever pays comes off it by an edit, until everyone is settled; never re-posted.

## /dues is one message (Telegram)

`handlers/dues_hub.py`: each screen is a view `(cid, arg) → (text, keyboard)`
drawn by `show` in the message that was tapped (the game-over reminder too);
`live_sync` → `sync_views` redraws what changed. A tap never adds a message:
only results are posted (penalties saved, the settled game, a reminder, a new
address). A new screen is a view in `_VIEWS`, with a way back. Something else
taking the message over calls `release`, which also drops a question waiting
for a reply there; `ask` puts one. Penalties are one screen on both surfaces —
everyone once, pick a penalty, tap names, one save through
`dues.save_penalties` (one penalty a player, one group post). The Settle button
carries the share it showed: if the amounts changed since, it shows them again
instead of charging. Nothing is settled by a typed reply. Where money goes is
two lines at most (`money_lines` / `_moneyGoes`, from `dues.pay_addresses`):
ground share → collector, fines → fund; one line when it is one address.
Picking a collector is not posted; the settled game's post names them.

## Who a member pays, and who got the money

`dues.payees(chat, user)` is the one split of what someone owes: each game's
cost to its collector, penalties and the rest to the fund; the amounts add up
to the balance. `/my_dues`, reminders, the web card and its QR, the portal and
"Who received it?" all read it — never show the whole balance next to one
address. A credit not tied to a game clears what was owed when it was recorded,
never a later fine first; a season reset starts clean, and
`_refuse_past_season` guards every write to a settled game. Its `to`
(`payee_name`) is who to pay in words: the collector, "the treasury (fines)"
for penalties only, else the treasury or the group. `mark_paid(receiver=…)` (None = whoever they owe, "fund", a
collector's id) and `self_paid` write a payment row per game (memo
`collected by <name>` / `to the fund`), and a collector who paid the ground
gets a matching `received` row (+): the cash pays their ground credit back.
`_received_deltas` keeps those rows equal to what was collected, also when the
collector changes or an account is merged; the nightly audit checks it.
Payments from before 2026-12-27 were not counted: they stay as they are, and
`scripts/data_audit.py --collector-credits` lists them. In a dues group the
per-head fee shown before the game is the rounded share it will charge
(`dues.expected_share`).

## The web dues page

Manage dues has four parts (`duesTab`): To do / Settle / Money / Settings.
Settle walks Players (and penalties) → Cost → Check; what's picked or typed is a
draft (`_penSet`, `_settleDraft`; both survive a background redraw) that Next
sends once, and only what changed.
Check shows the server's own sums (`game_preview`), never the page's.
`web_layout_check.js` walks it at 320px (`DUES_SHOTS=<dir>` saves pictures).

## Dues settings: Telegram and web

The web page (Dues → Manage dues → Settings) has every dues setting Telegram has, on
the same `services/dues.py` functions; a new one goes on both. The web form
sends every field, so `PATCH …/dues/settings` tells the group only what
changed (where money goes, rotation). `add_adhoc(rollcall_id=…,
known_identity=…)` adds a player to exactly one settled game and refuses
someone already charged for it.

## Dues & Treasury ledger rule

`dues_entries` and `fund_transactions` are **append-only**. Never `UPDATE` or `DELETE` rows in these tables. Corrections are compensating entries (a new row with the opposite-signed amount). This invariant is the durability backbone of the financial system — if data is lost from the DB, the group-chat announcement history (which always posts, even in shh mode) is the reconstruction source.

Consequences:
- A ledger reader in `db.py` raises when the read fails; it never answers 0 or
  an empty list (a reversal would skip the fund, a reset zero the wrong sum).
- New dues/fund services must use `db.add_dues_entry` / `db.add_fund_transaction` only — never raw UPDATE.
- Reversals write `cancel_credit` / `adjustment` entry types, not deletes.
- `game_closures` is NOT append-only (it stores metadata, not money rows) — its `collector_uid` fields may be updated via `update_game_closure_collector`.

Several writes that belong together (a penalty is a dues row AND a fund row)
go in `with db.transaction():` or `@db.atomic` — one commit, all rolled back
on an error, webhooks dropped with them. Synchronous code only: never `await`
inside. A game's collector address belongs to that collector: changing the
collector drops it, `collector_upi=""` clears it, `None` keeps the same
person's (`dues.set_collector`). Dues is switched on through `dues.enable`
only (it stamps the epoch).

A fee is free text. `models.per_head_fee()` is the one per-head answer (web:
`fee_per_head`); never parse a fee in the page.

## The dues record

`services/dues_record.py` keeps one CSV per group from which its dues can be
rebuilt without the database. Sunday evening the weekly dues reminder carries it
(one message: the reminder is the file's caption, `_remind_with_record`); with
no reminder, or one too long for a caption (1024), `post_weekly` sends it alone
and silent if money moved. Never posted or edited in between (owner,
2026-12-31); `tick` keeps the copy in `BACKUP_DIR/dues` 5 minutes behind the
ledger. Its totals are `remind_dues`' own. Mailed on Sundays to admins who
asked. With fewer entries than the last record had, a new file is started, the
old one never overwritten, and the next post says so: that count is also kept
in the folder, outside the database. `restore` (only through `scripts/restore_dues_record.py`) appends
what is missing; an entry is tied to a game only if id, title and opening time
match. A new column on `dues_entries`, `fund_transactions` or `game_closures`
that changes what someone owes joins `build` and `restore`; the dues random
season rebuilds every season from its record.

## Money and currencies

A group's currency is `chats.currency` (ISO code, `INR` default). Every amount
— ledger, fund, closures, penalty tiers, round step — is a whole number of
the currency's smallest unit as `rollCall/money.py` defines it: INR = paise,
USD/EUR/GBP… = cents. ₹ was whole rupees until 2026-12-27 and those rows are
never edited: a money row written since carries `paise = 1`, one without it in
a ₹ group is read ×100 (`db._AMOUNT` in SQL, `db._money_rows` for dicts — any
new query on `amount` or a closure's amounts uses them; never a bare
`SUM(amount)`, and never rows with an amount returned unconverted: the monthly
treasury statement showed ₹350 as ₹3.50). `chats.paise` marks a group that counts in paise (all, from the
first start). Shares are exact by default (`dues_round_step` 1 = one paisa).
An amount in a button carries its unit (`_btn_amount`), and the web page sends
`X-Money-Decimals`, so a button or page from before is never read as paise.
The older integration tests run with `money.EXACT = False`. Arithmetic stays exact
integers; only the edges convert: `money.parse(chat, text)` for anything a
person types (sign, ₹/$/€ or the code, commas, up to the currency's decimals),
`money.fmt(chat, amount)` for anything shown, `money.as_number` for files, the
web page's `_money()` / `_moneyIn()` with the `currency` the group payload
carries. Never write `f"₹{x}"` (tests/test_money.py fails on it) and never
change a currency's decimals (stored integers would be re-read). The currency
changes only while the group has no dues/fund rows (`dues.set_currency`, also
re-sizes round step and penalty tiers via `money.typical`). UPI (QR, upi://,
VPA format) is INR-only (`money.upi_ok`); other groups store any payment
handle. The `dues.posted` webhook carries `currency` and `currency_decimals`.

## Principals (app-local identity)

`principals` + `principal_bindings` are an identity that doesn't belong to a
chat platform. A principal is a person; bindings map them to zero or more
platform accounts (`telegram:168415137`, `discord:…`, or none at all for an
email login). Linking two accounts is adding a second binding.

The 11 tables keyed on `tg_user_id` are **not** re-keyed. A person without
Telegram gets an id from `identity_space.py` instead (see below), so those
tables work unchanged; the principal is what an email login resolves to.

- `services/principals.py` is the only entry point; `for_telegram()` is called
  wherever identity is established, so principals stay current.
- `(platform, platform_user_id)` is UNIQUE **in the schema**, not checked in
  Python: "one account, one person" is exactly the invariant a race between
  two concurrent first-logins would break.
- `link()` refuses an account already bound to anyone — silently re-pointing
  it would merge two people's history on a typo.
- `backfill_from_telegram()` runs idempotently; without it "the same person"
  would mean different things either side of the deploy.
- `acting_user_id(principal)` is the ONE rule for which user id a person acts
  under: their Telegram id if bound (so an existing member who adds an email
  signs in as exactly that member), else `identity_space.local_user_id()`.
  Derived, never stored.

## Web-only people and groups (identity_space)

Telegram ids have at most 52 significant bits, so `identity_space.py` hands
out this app's own ids where Telegram never will — people at `2**52 + principal_id`,
web-only groups at `-(2**52) - n` — both under `2**53` so they survive JSON
numbers in the browser. Consequences:

- A local person is a real user everywhere (`isinstance(uid, int) and uid > 0`):
  votes, stats, ghosts and dues key on them like any member, not as a guest.
- **Nothing naming a local id may reach Telegram.** `chat_outbox.refuse_local_ids`
  (inside the same wrapper as pacing) raises Telegram's own 400 "chat not
  found" for any request whose `chat_id`/`user_id` is local, so every
  best-effort send already copes. Mirror/announce paths also skip web-only
  chats up front to keep logs quiet — the guard is the safety net, not the
  mechanism. Never build a `tg://user?id=` link for a local id (bot_state's
  `format_mention*` already don't).
- Web-only groups are always `admin_source='local'`: `api/web_admin.check_web_admin_live`
  reads only `web_admins` for them (and for any chat that opted into local),
  and `services/admin.set_admin_source` refuses `platform` for them. Owners
  grant/remove admins via `services/local_groups`.
- Email sign-in (`services/email_auth.py`): single-use 15-minute codes, stored
  hashed in `email_login_codes` (purged by `memory_prune_loop`), redeemed by
  POST from the page so a mail scanner can't spend them. Linking an email to a
  Telegram member needs a **global** identity token — a chat-bound /weblogin
  token must never mint a login that works everywhere. An address bound to one
  person is never re-pointed to another. A link code is only redeemable by the
  Telegram sign-in that asked for it (checked before the code is spent) —
  otherwise a stranger could bind your address to their account.
- Duplicate accounts (`services/account_merge.py`): an email-only account found
  while linking is offered for merge; the merge token is scoped to BOTH ids.
  Votes/stats/teams/admin grants are re-keyed (Telegram row wins on conflict,
  but the stronger vote counts; higher role wins; refused while both are IN or
  waiting on one open game), dues move by a pair of compensating `adjustment` entries
  (the ledger stays append-only), and `principals.merged_into_user_id` makes the
  old local tokens verify as the Telegram id (`api/identity._follow_merge`, the
  one DB lookup on that path, local ids only).
- `chats.join_approval` (on for new web-only groups, off for everyone else):
  joining from the link files a `join_requests` row an admin approves, and web
  votes come from members only — guests too. Telegram members are never gated
  in Telegram groups. One rule: `services/local_groups.gate_web_vote`.
- Quiet logs: `chat_outbox.install_log_filter()` (runner + bot_state) drops
  log records caused by `refuse_local_ids` — handler-level, since records from
  child loggers bypass root-logger filters. Real Telegram errors log unchanged.
  The panel path (`_update_panel`) returns early for web-only chats.

## Email-only people: notices and their account

- **Notification emails** (`services/email_notify.py`): an email-only member
  (local id, no Telegram binding) gets by email what Telegram members get in
  Telegram — the per-person notices that go through `push.notify_users`
  (waitlist promotion, not-voted reminders, dues) plus "a rollcall opened".
  `principals.email_notify`: `auto` (default — only when they have no web push
  on for that group, so nobody hears twice), `always`, `off`. Never emailed:
  Telegram members, even with a linked email. Queued in `email_outbox` (no
  network at the call site), sent from the minute tick with its own time budget
  (never `wait_for` — a cancel mid-send would send twice), 4 attempts with
  backoff. Caps: 10/person/day, 300/hour overall, same message not repeated
  within 6h; `security` notices (email changed) skip prefs and caps. Every mail
  carries RFC 8058 one-click unsubscribe; the token never expires, and GET only
  shows a button (mail scanners open links) — POST unsubscribes.
- **Account** (`services/account.py`, `/auth/account*`, global tokens only):
  change email (link to the NEW address, usable only by this account on its
  device; old address told), sign out everywhere, delete (email-only accounts).
- **Sign out everywhere** = `principals.tokens_valid_after`, checked in
  `api.identity.verify_identity_token` (`_revoked`). A token's issue time is
  `exp - IDENTITY_TOKEN_TTL_SECONDS`, so **every identity token must be minted
  with the default TTL** — a shorter one would look issued earlier and be
  refused after a sign-out. Cached per user id for 30s; fails open on a DB
  error (signature + expiry still apply).
- **Delete** keeps the groups' records (votes, stats, the append-only ledger)
  under the id; removes email, name, memberships, admin grants (through
  `services.admin.revoke_admin`), API keys they issued, push, queued mail,
  codes, sessions.
- **Membership** for people the bot can't see (local ids anywhere, everyone in
  a web-only group): `services/local_groups` — `membership`, `join`, `leave`,
  `remove_member`. A member is an **active** `chat_members` row
  (`db.is_active_chat_member`): leaving/removal keeps the row for history, so
  never treat "has a row" as "is a member" in a gate. Leave/remove/delete are
  refused while the person is on an open rollcall (`on_open_rollcall`).
- Merge routes take the email token **unfollowed** but still revocable:
  `api.identity.verify_identity_token_unfollowed`, never a raw `_verify`. Refused
  while they're IN/MAYBE/waiting on an open rollcall, or the only owner of a
  group that has other members.

## Web-admin roles

`web_admins.role` is `owner` or `admin`, and `chats.admin_source` is `platform`
(ask Telegram who the admins are — today's only behaviour) or `local` (this
app's own `web_admins` list is the source of truth). Both are additive: every
existing chat reads `platform`, so nothing changes until a chat opts in.

The rules live in `services/admin.py`, never at the call site, because they
guard one unrecoverable state — **a chat with no owner that has also stopped
asking Telegram cannot be administered by anyone**, and there is no recovery
short of editing the database:
- only an owner may promote, demote, or change `admin_source`
- the last owner cannot be demoted
- a chat cannot switch to `local` without an owner
- the schema reconciler promotes each chat's earliest grant to `owner`, so no
  existing group is left ownerless

Note `set_web_admin` must stay an upsert. It was `INSERT OR REPLACE` on SQLite,
which deletes and re-inserts the row — that silently reset `role` on every
`/weblink`.

## Environment variables

| Var | Default | Purpose |
|---|---|---|
| `TELEGRAM_TOKEN` / `API_KEY` | required | bot token |
| `DATABASE_URL` | `sqlite:///rollcall.db` | sqlite or postgres dsn |
| `WEBHOOK_URL` | unset (long-poll) | enable webhook mode |
| `WEBHOOK_SECRET_TOKEN` | auto-generated when `WEBHOOK_URL` is set | verifies `/webhook` POSTs actually came from Telegram (checked against the `X-Telegram-Bot-Api-Secret-Token` header) — no persistence needed, re-registered with Telegram on every restart |
| `HEALTH_CHECK_PORT` | `8080` | health server port |
| `DB_POOL_MINCONN` | `1` | PG pool min |
| `DB_POOL_MAXCONN` | `5` | PG pool max — raise if `/health` reports `db_pool_saturated` |
| `STRUCTURED_LOGS` | unset | `true`/`1`/`yes` → JSON logs |
| `SENTRY_DSN` | unset | optional, requires `sentry-sdk` |
| `SENTRY_TRACES_SAMPLE_RATE` | `0.0` | sentry tracing % |
| `RELEASE_VERSION`, `ENVIRONMENT` | unset / `production` | sentry tags |
| `REST_API_ENABLED` | unset | `true`/`1` → start FastAPI on `REST_API_PORT` |
| `API_DOCS_ENABLED` | unset | `true`/`1` → serve `/api/docs`, `/api/redoc`, OpenAPI schema. Off by default: unauthenticated **and** on the rate-limiter bypass list, so a tunnel-exposed deployment would otherwise publish a free, unthrottled map of every endpoint |
| `REST_API_PORT` | `8081` | port for REST API + Mini App static files |
| `REST_API_HOST` | `127.0.0.1` | bind address for REST API |
| `CORS_ALLOWED_ORIGINS` | derived from `WEB_BASE_URL` | comma-separated allowed origins. Defaults to `WEB_BASE_URL` (not `*`) because identity tokens are long-lived — a wildcard origin lets a leaked token read authenticated responses cross-origin. Falls back to `*` only when `WEB_BASE_URL` is also unset |
| `REST_API_RATE_LIMIT_WINDOW_SECONDS` | `60` | sliding-window length for the REST rate limiter |
| `REST_API_RATE_LIMIT_MAX_REQUESTS` | `60` | max requests per window, per bearer token (hashed) or client IP |
| `VAPID_PUBLIC_KEY` / `VAPID_PRIVATE_KEY` | unset (auto-generated) | Web-Push keypair. Unset is a **working** setup, not a disabled one: `services/push.py` generates a pair on first use and stores it in `system_config`. Set them only to pin the keys across a lost or moved database — new keys invalidate every existing subscription (members must re-subscribe) |
| `TRUSTED_PROXY_IPS` | `*` | direct peers trusted to set `X-Forwarded-For` (so `request.client`/rate-limit buckets see the real visitor IP, not the proxy's). With `*` uvicorn reads the **left-most** entry, which the visitor controls whenever a proxy appends (`$proxy_add_x_forwarded_for`) — so `*` is safe only because blobsystems' nginx **replaces** the header with `$http_cf_connecting_ip`. Keeping `REST_API_PORT` off the host is necessary but not sufficient; tighten to the proxy's IP/CIDR too if that ever changes |
| `MINIAPP_URL` | unset | public URL of `/miniapp/` — sets Telegram menu button on startup |
| `WEB_BASE_URL` | unset | public base URL (e.g. `https://yourdomain.com`) — enables magic-link web voting; if unset `/weblink` shows a config warning and no link is appended to panels |
| `TG_LOGIN_WIDGET` | unset | `true`/`1` → offer Telegram's Login Widget as a sign-in option on the group page. Set this **only after** running `/setdomain` in BotFather for this deployment's domain: without that registration Telegram renders its own error ("Username invalid" / "Bot domain invalid") inside a cross-origin iframe the page cannot read, so the visitor sees a broken third sign-in option. Off by default; the deep link and guest voting are unaffected. Turning it on also adds `'unsafe-eval'` to the CSP's script-src — the widget `eval()`s its `data-onauth` string; nothing of ours evals |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASSWORD` / `SMTP_FROM` / `SMTP_STARTTLS` | unset (email sign-in off) | outgoing mail for email sign-in. Email sign-in is offered only when `SMTP_HOST`, `SMTP_FROM` **and** `WEB_BASE_URL` are set. Port 465 uses implicit TLS; any other port uses STARTTLS unless `SMTP_STARTTLS=false` |
| `HUMAN_CHECK` | `pow` | CAPTCHA for actions that need no sign-in — guest votes and sign-in emails (`services/human_check.py`). `pow`: self-hosted proof of work (~1s in the browser, nothing external, single-use challenges); `turnstile`: Cloudflare Turnstile (needs both keys below; falls back to `pow` without them, never to off); `off`. Passing gives a 12-hour pass; signed-in people skip it. Missing pass → HTTP 428 |
| `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY` | unset | Cloudflare Turnstile keys for `HUMAN_CHECK=turnstile`; the CSP then allows `challenges.cloudflare.com` (script + frame) |
| `IDENTITY_SECRET` | unset (falls back to the bot token) | signing key for web/portal identity tokens. Unset keeps today's behaviour exactly — the key is derived from `TELEGRAM_TOKEN`, which means identity can't work without Telegram. Setting it decouples the two. **Verification accepts every configured key**, so setting this on a running deployment does NOT sign anyone out: existing tokens stay valid for the rest of their 30-day life while new ones are minted under the new key. Once that window passes the bot token can be rotated or removed with no user impact |
| `APP_UID` / `APP_GID` | unset (`0` = root) | user the bot, db-backup and watchdog containers run as (compose `user:`). Switch order matters: set both, `make fix-perms` (stops containers, `chown`s `DATA_DIR` + `./logs`), then `make build`. `check-data-dir` refuses to start while anything in those dirs isn't owned by `APP_UID` — a bot that can't write its DB looks like a healthy container |
| `MEMORY_MODE` | unset | `true`/`1` → in-memory SQLite, all data lost on restart (original v1 behaviour); overrides `DATABASE_URL` |
| `BACKUP_DIR` | `/app/data/backups` | where the db-backup sidecar writes snapshots, and where `/health` + `/health` (bot command) look to report backup freshness |
| `BACKUP_MAX_AGE_HOURS` | `48` | newest snapshot older than this is reported as `backup=STALE` by `/health` and `make backup-check`. Deliberately never causes a 503 — a stale backup doesn't mean the bot is unhealthy, and returning 503 would make Docker restart a working bot |
| `BACKUP_SYNC_MAX_AGE_HOURS` | `6` | age of the newest **successful** off-site copy before `/health` reports `offsite=STALE`. The sidecar used to run `rclone copy … \|\| true`, so a remote rejecting writes was indistinguishable from one that worked; it now stamps `BACKUP_SYNC_STATE_DIR/last-success` only on success and `backup_status.remote_sync_freshness()` reads that file's age. Like `backup=`, never a 503 — the bot is serving fine and restarting it fixes nothing about a broken remote. `NA` when `RCLONE_REMOTE` is unset, because off-site backup is a choice and not a fault |
| `BACKUP_SYNC_STATE_DIR` | `/app/data/sync-state` | where that stamp lives. Its own writable mount because `/backups` stays read-only in the sync sidecar — it must never be able to alter the snapshots it ships |
| `AUDIT_AFTER_BACKUP` | `on` | `off` stops the data audit the db-backup sidecar runs on each new snapshot (`scripts/data_audit.py`, a temp copy). On: every group's stats, money, open rollcalls and owners checked, plus the append-only ledger against last night's |
| `AUDIT_STATE_DIR` | `/app/data/audit-state` | where the audit writes `last.json` (read by `/health` as `audit=`; FAIL/ERROR/STALE → DEGRADED → watchdog DM, never a 503) and `ledger.json` (per-row digests of `dues_entries`/`fund_transactions`). Set the same on the bot and the sidecar |
| `AUDIT_MAX_AGE_HOURS` | `BACKUP_MAX_AGE_HOURS` | an OK result older than this reports `audit=STALE` — the audit, or the backup it runs after, stopped |
| `GHOST_AUTOFORGIVE_DAYS` | `7` | days an ended rollcall may sit unreviewed before `periodic_jobs._ghost_auto_forgive` treats it as "everyone who was IN attended" and forgives one absence each; `0` disables. Only ever decrements — an unreviewed session never recorded a ghost against anyone |
| `UPDATE_STALE_HOURS` | `24` | total inbound silence before `/health` reports `no_updates`. Two signals here, doing different jobs: `bot_state.update_ages()` tracks the last update **per type** and is shown on `/health` to *diagnose* ("commands 2m ago · button taps 3d ago" names the fault), while only **total** silence is allowed to alarm — a per-type alarm cannot tell a broken group from one that never taps buttons. The unambiguous alarm is `bot_state.check_update_delivery()`, which asks Telegram hourly what it will actually deliver and flags `undelivered_<type>` when our requested list isn't stored. Never a 503: a deaf bot still serves web/REST, and restarting doesn't fix Telegram's delivery config |
| `DOWNTIME_MIN_MINUTES` | `5` | a boot gap shorter than this is recorded but not announced, so a routine `make build` restart doesn't page anyone. The bot stamps a heartbeat into `system_config` every minute (`uptime.py`, called from the `check_reminders` minute tick) and compares it to the clock on the next boot; the gap is DMed to `WATCHDOG_CHAT_ID`/`ADMIN1` from `_post_connect_setup`, i.e. **after** Telegram is reachable — a long outage is usually a network outage, so announcing at boot would send it into the void. This is the only downtime record that survives an outage which took the watchdog container down too |
| `RELEASE_ANNOUNCE` | `on` | `off` stops the automatic post of a new version to every group (`services/release_notes.py`). The web page's "What's new" still shows it |
| `RELEASE_MARK_FILE` | `/app/data/release_announced` | the announced version, also kept outside the DB so a restored older backup never re-posts a release |
| `WATCHDOG_CHAT_ID` | falls back to `ADMIN1` | where the watchdog sidecar sends alerts. The watchdog polls `/health` and DMs a human when the bot is unreachable or reports DEGRADED — the only component that *notifies* rather than just recovers. Needs the target to have DMed the bot once (Telegram forbids bots opening a conversation); with neither this nor `ADMIN1` set it logs a reminder and alerts nobody |
| `WATCHDOG_INTERVAL_SECONDS` | `300` | how often the watchdog polls `/health` |
| `WATCHDOG_FAILURES_BEFORE_ALERT` | `3` | consecutive bad polls before alerting — rides out a routine restart without paging anyone |
| `WATCHDOG_REPEAT_HOURS` | `12` | while still broken, how often to re-send the alert, so a real outage isn't announced once at 3am and then never mentioned again |
