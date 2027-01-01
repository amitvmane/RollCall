# RollCall Bot

A feature-rich Telegram bot for tracking event attendance in group chats. Members can mark themselves as **in**, **out**, or **maybe** for any event — with support for multiple simultaneous roll calls, waitlists, fee splitting, reminders, templates, ghost tracking, and more.

[![CI](https://github.com/amitvmane/RollCall/actions/workflows/ci.yml/badge.svg)](https://github.com/amitvmane/RollCall/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-11.4-green)](rollCall/version.json)

---

## Features

- **Attendance tracking** — in / out / maybe with optional comments
- **Multiple roll calls** — run up to 3 events simultaneously in one group
- **Attendance limits & waitlists** — cap attendees; overflow goes on a waitlist; promoted users get a private DM
- **Proxy responses** — mark attendance on behalf of non-Telegram members (`/sif`, `/sof`, `/smf`) — also available from the group web page for web admins
- **Event details** — title, date/time, location, and fee with automatic per-person cost splitting
- **Templates & scheduling** — save reusable configs; weekly, biweekly, or monthly auto-start; `/repeat` clones last week's game in one command
- **Reminders** — scheduled notifications before events; auto-closes at event time; `/auto_buzz` pings only non-voters before close; `/buzz_mute` stops pinging people who ignore buzz after buzz (`/buzz_unmute` brings one back)
- **💰 Dues & Treasury** — `/settle_dues` splits the ground fee per head with a UPI QR to pay; configurable penalty tiers (late/no-show), waivers, collector flow with UPI memory, group fund, weekly dues reports & reminders — all on an append-only, tamper-evident ledger where every transaction is announced in the chat. `/new_season` resets balances for a fresh season without deleting history
- **Ghost tracking** — record no-shows per user, show leaderboard, prompt for reconfirmation on repeat offenders
- **Achievement badges** — streak and games-played milestones announced at close and shown on the web leaderboard
- **Statistics & history** — per-user attendance rate, streaks, personal bests, paginated session history, monthly wrap-up card & treasury statement
- **In-place panel editing** — votes update the panel message instead of flooding the chat
- **Admin audit log** — every admin action recorded; viewable with `/audit_log`
- **Admin controls** — restrict commands to designated group admins; manual status override with `/set_status`
- **Web voting** — shareable browser links for non-Telegram users; permanent per-group bookmarkable URL that works even when Telegram is down; installable PWA with push notifications
- **Manage your group from the web** — the group web page covers everything day-to-day: move/remove voters, create and edit templates, deep stats (session history, ghost leaderboard, response-time leaderboard), settings — sign in with Telegram, no token needed
- **Nobody is mixed up** — two people with one name are shown with their username, "Amit (amit_k)", on every list, dues screen, post and export. Someone new without a username isn't added next to a namesake, and a guest needs a different name
- **Merge identities** — fold a repeated proxy name into the real member (or another proxy) it belongs to; stats, dues, streaks and ghost tracking combine retroactively, and unmerging is always safe (nothing is deleted, only un-linked)
- **User portal** — cross-group personal dashboard (`/portal/`): attendance, streaks, upcoming games, dues balance
- **Flexible web login** — Telegram deep-link verify, Telegram Login Widget (no app needed), admin-issued single-use links (`/weblogin`), and personal login codes (`/mytoken`) that work even when Telegram itself is unreachable
- **Telegram Mini App** — in-app voting interface via the Telegram menu button (no browser switch)
- **REST API** — FastAPI layer with bearer-token auth; powers the web + Mini App frontends. Name a rollcall by its permanent `id` (`/api/v1/chats/{chat_id}/rollcalls/by-id/{rollcall_id}/…`, e.g. `…/votes`). The older `/rollcalls/{rc_number}/…` paths were removed on 2 December 2026 and answer 410 with the `by-id` path. Partner apps: group admins make app keys and webhooks under Admin → 🔌 Integrations — see [docs/API.md](docs/API.md)
- **Webhook mode** — opt-in webhook support via `WEBHOOK_URL` env var (falls back to long-polling)
- **Dual database support** — SQLite (default) or PostgreSQL
- **Docker-ready** — Dockerfile + Docker Compose with Cloudflare Tunnel and daily-DB-backup sidecars
- **Health checks** — HTTP `/health` and `/ping` endpoints on port 8080

---

## Quick Start

> **Setting this up from scratch?** [**docs/SETUP.md**](docs/SETUP.md) is the
> full walkthrough — prerequisites, the BotFather steps (including the privacy
> setting people always miss), SQLite *and* PostgreSQL, how to verify it
> worked, backups, and troubleshooting. The rest of this section is the short
> version for people who've done this before.

### Prerequisites

- Docker 20.10+ with the Compose **v2** plugin (`docker compose version`), or
  Python 3.12 to run it directly
- A Telegram Bot Token from [@BotFather](https://t.me/BotFather), with
  **privacy mode disabled** (`/setprivacy` → Disable) — otherwise the bot can't
  see group messages and every command silently does nothing
- The bot added as an **admin** in your Telegram group
- `sqlite3` and `make` on the host for the convenience targets

### Docker (recommended)

```bash
git clone https://github.com/amitvmane/RollCall.git
cd RollCall
cp .env.example .env      # set API_KEY (bot token) and ADMIN1 (your user ID)

make migrate-data         # create the data directory outside the git tree
make up                   # start the bot + backup sidecar
make logs
```

For PostgreSQL instead of SQLite, set
`DATABASE_URL=postgresql://rollcall:rollcall@postgres:5432/rollcall` in `.env`
and use `make up-postgres` — it starts a Postgres container, waits for it to be
healthy, then starts the bot. See
[docs/SETUP.md](docs/SETUP.md#option-b--docker--postgresql).

### Bare Python

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # set API_KEY
cd rollCall && python runner.py
```

### Using the Makefile (recommended)

The bundled `Makefile` wraps Docker Compose into a one-command workflow for
the bot itself. **It does not manage a Cloudflare Tunnel** — the maintainer's
own deployment fronts this bot from a separate private repo, and a few
targets below (marked ⚠️) default to that maintainer's own domain/containers
and won't do anything useful on a fresh clone. Everything else works for
anyone. For your own tunnel, see [Web App](#2-web-app-browser-voting-for-non-telegram-users) below.

**Prerequisites:** Docker with the Compose plugin (`docker compose`), a
configured `.env` (`cp .env.example .env` and fill in `API_KEY`/`ADMIN1`), and
`sqlite3` on the host for the token/link helper targets.

```bash
make            # or `make help` — list every target
make up         # start/recreate the bot container
make status     # container status + Telegram/health reachability
make logs       # tail bot logs (Ctrl+C to stop)
make restart    # restart the bot to pick up .env changes
make down       # stop all containers
```

| Group | Target | What it does |
|---|---|---|
| **Lifecycle** | `make up` | Start/recreate the bot + backup sidecars |
| | `make up-postgres` | Start PostgreSQL, wait for it, then start the bot |
| | `make down` | Stop all containers |
| | `make restart` | Restart the bot (picks up `.env` changes) |
| | `make build` | Rebuild the bot image and restart |
| **Observability** | `make logs` | Tail bot logs |
| | `make logs-cf` ⚠️ | Tails the maintainer's own tunnel container — not present on a fresh clone |
| | `make status` | Container status + `/health` + backup freshness; the "Cloudflare" line ⚠️ checks the maintainer's own tunnel/proxy |
| | `make url` ⚠️ | Prints `WEB_BASE_URL` if you've set it, otherwise the maintainer's own domain |
| | `make chats` | List known groups with their chat IDs |
| | `make notify` | DM all voting links to `ADMIN1` (prints them if Telegram is unreachable) |
| | `make db-counts` | Row counts for the main tables (SQLite or Postgres) |
| | `make db-shell` | SQL shell on whichever database this deployment uses |
| **Backups** | `make backup-now` | Take a snapshot immediately |
| | `make backup-list` | List local snapshots, newest last |
| | `make backup-check` | Exit 1 if the newest snapshot is missing/stale/truncated — **put this in cron** |
| | `make backup-remote` | Start the off-site rclone sync sidecar |
| | `make backup-remote-ls` | List what's actually on the remote |
| | `make restore FILE=<path>` | Restore a snapshot (stops the bot, keeps a pre-restore copy) |
| | `make restore-remote` | Fetch the newest off-site snapshot and restore it |
| | `make migrate-data` | Move the database out of the git tree into `DATA_DIR` |
| **Tokens** | `make token [LABEL="..."] [DAYS=N]` | Issue a **global** admin API token (all groups) |
| | `make group-token CHAT=<id> [SCOPES=read,vote] [LABEL="..."] [DAYS=N]` | Issue a token scoped to one group (`make chats` for the ID) |

> Everything except the ⚠️ targets is a plain, generic wrapper — safe to use
> regardless of how you're exposing the bot.

---

## Configuration

Copy `.env.example` to `.env` — it documents **every** supported variable,
grouped and commented with its default. Uncomment a line to override it; leave
it commented to keep the default. Only `API_KEY` is required. The most common
variables:

| Variable | Required | Description |
|---|---|---|
| `TELEGRAM_TOKEN` (or `API_KEY`) | Yes | Telegram Bot Token from @BotFather |
| `ADMIN1` | No | Telegram user ID of first super-admin |
| `ADMIN2` | No | Telegram user ID of second super-admin |
| `DATABASE_URL` | No | PostgreSQL URL — omit to use SQLite |
| `DATA_DIR` | No | Host directory for the SQLite DB and snapshots (default: `../rollcall-data`, outside the git tree) |
| `BACKUP_INTERVAL_SECONDS` | No | Seconds between local snapshots (default: `86400`) |
| `BACKUP_RETENTION_DAYS` | No | Days of local snapshots to keep (default: `7`); off-site copies are kept forever |
| `RCLONE_REMOTE` | No | rclone remote for off-site backups, e.g. `b2:rollcall-backups` — unset disables off-site sync |
| `BACKUP_DIR` | No | Where snapshots live (default: `/app/data/backups`); also where `/health` reads backup age from |
| `BACKUP_MAX_AGE_HOURS` | No | Snapshot older than this reports as `STALE` in `/health` and `make backup-check` (default: `48`). Never causes a 503 |
| `AUDIT_AFTER_BACKUP` | No | `on` (default): after each snapshot the db-backup sidecar runs `scripts/data_audit.py` on a temp copy — every group's stats, money, open rollcalls, owners and ledger checked; `/health` shows `audit=`, the watchdog DMs on FAIL. `off` skips it. Full list: `make data-audit`; after a restore/merge you've checked, `make data-audit-accept` resets the ledger baseline |
| `AUDIT_STATE_DIR` | No | Where the audit result and ledger digests are kept (default: `/app/data/audit-state`) |
| `AUDIT_MAX_AGE_HOURS` | No | An OK audit older than this reports `audit=STALE` (default: `BACKUP_MAX_AGE_HOURS`) |
| `WEBHOOK_URL` | No | Public HTTPS URL to enable webhook mode |
| `HEALTH_CHECK_PORT` | No | HTTP port for health endpoints (default: `8080`) |
| `REST_API_ENABLED` | No | `true` to start FastAPI on port 8081 (required for web voting + Mini App) |
| `REST_API_PORT` | No | FastAPI port (default: `8081`) |
| `WEB_BASE_URL` | No | Your public HTTPS base URL — enables web voting links in panels and `/weblink` |
| `MINIAPP_URL` | No | Public URL the Telegram menu button opens — point it at `<WEB_BASE_URL>/web/`. The old standalone `/miniapp/` app is retired and redirects there |
| `TG_LOGIN_WIDGET` | No | `true` offers Telegram's Login Widget on the group page. Run `/setdomain` in BotFather first. Also adds `'unsafe-eval'` to the page CSP, because the widget `eval()`s its callback |
| `IDENTITY_SECRET` | No | Signing key for web/portal identity tokens. Unset = derived from the bot token (today's behaviour). Set it to decouple identity from Telegram; safe to set on a running deployment, nobody is signed out |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASSWORD` / `SMTP_FROM` / `SMTP_STARTTLS` | No | Outgoing mail for email sign-in (people without Telegram, or members adding an email). Offered only when `SMTP_HOST`, `SMTP_FROM` and `WEB_BASE_URL` are set; port 465 = implicit TLS, otherwise STARTTLS |
| `HUMAN_CHECK` | No | CAPTCHA for guest votes and sign-in emails: `pow` (default — self-hosted proof of work, nothing external), `turnstile` (Cloudflare Turnstile, needs the two keys below) or `off` |
| `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY` | No | Cloudflare Turnstile keys, used when `HUMAN_CHECK=turnstile` |
| `GHOST_AUTOFORGIVE_DAYS` | No | Days before an unreviewed session counts as "everyone attended" (default: `7`, `0` disables) |
| `WATCHDOG_CHAT_ID` | No | Where the watchdog sidecar DMs alerts (default: `ADMIN1`); that account must have DMed the bot once |
| `WATCHDOG_INTERVAL_SECONDS` | No | Watchdog `/health` poll cadence (default: `300`) |
| `WATCHDOG_FAILURES_BEFORE_ALERT` | No | Consecutive bad polls before alerting (default: `3`) |
| `WATCHDOG_REPEAT_HOURS` | No | Re-alert cadence while still broken (default: `12`) |
| `BACKUP_SYNC_MAX_AGE_HOURS` | No | How old the last *successful* off-site copy may be before `/health` reports `offsite=STALE` (default: `6`). Only meaningful when `RCLONE_REMOTE` is set |
| `BACKUP_SYNC_STATE_DIR` | No | Where the off-site sync sidecar stamps its last success (default: `/app/data/sync-state`) |
| `UPDATE_STALE_HOURS` | No | How long the bot may receive **nothing at all** from Telegram before `/health` reports `no_updates` (default: `24`). Deliberately generous — a quiet group overnight must never page anyone. A single stale update *type* is shown on `/health` but never alarms |
| `DOWNTIME_MIN_MINUTES` | No | How long a gap must be before the bot announces it on recovery (default: `5`). Shorter gaps are still recorded and shown in `/health`, they just don't ping you — so a routine redeploy stays quiet |
| `RELEASE_ANNOUNCE` | No | `off` stops the automatic post of a new version's release notes to every group after a deploy (default: `on`). It posts once per new version number, never for fixes to the same version or restarts; the web page's "What's new" shows the notes either way |
| `RELEASE_MARK_FILE` | No | Second record of the last announced version, outside the database, so restoring an older backup never re-posts a release (default: `/app/data/release_announced`) |
| `API_DOCS_ENABLED` | No | `true` to serve `/api/docs`, `/api/redoc` and the OpenAPI schema. **Off by default** — they're unauthenticated and rate-limit-exempt, so on a publicly reachable deployment they hand any visitor a full map of every endpoint |
| `REST_API_HOST` | No | Bind address for the REST API (default: `127.0.0.1`) |
| `WEBHOOK_SECRET_TOKEN` | No | Auto-generated when `WEBHOOK_URL` is set — verifies `/webhook` POSTs really came from Telegram |
| `CORS_ALLOWED_ORIGINS` | No | Comma-separated allowed origins (default: your `WEB_BASE_URL`, not `*`) |
| `REST_API_RATE_LIMIT_WINDOW_SECONDS` | No | Rate-limit window in seconds (default: `60`) |
| `REST_API_RATE_LIMIT_MAX_REQUESTS` | No | Max requests per window per token/IP (default: `60`) |
| `TRUSTED_PROXY_IPS` | No | Peers trusted to set `X-Forwarded-For` (default: `*`). uvicorn then uses the *first* `X-Forwarded-For` entry, so the proxy in front must **replace** that header with one the visitor can't forge (e.g. `proxy_set_header X-Forwarded-For $http_cf_connecting_ip;`), not append to it — otherwise visitors can choose their own IP and bypass rate limits |
| `DB_POOL_MINCONN` / `DB_POOL_MAXCONN` | No | PostgreSQL pool bounds (default: `1` / `5`) — raise max if `/health` reports `db_pool_saturated` |
| `VAPID_PUBLIC_KEY` / `VAPID_PRIVATE_KEY` | No | Web-Push keypair. Unset disables push; rotating them forces members to re-subscribe |
| `MEMORY_MODE` | No | `true` for in-memory SQLite — **all data is lost on restart**; overrides `DATABASE_URL` |

**SQLite** (default) stores the database at `/app/data/rollcall.db` inside the
container, which is `$DATA_DIR/rollcall.db` on the host.  
**PostgreSQL** example: `postgresql://rollcall:rollcall@postgres:5432/rollcall`
(use `make up-postgres`, or point at any existing server).

### Where your data lives

`DATA_DIR` sets the host directory holding the SQLite database and its
snapshots. It defaults to `../rollcall-data` — deliberately **outside the git
working tree**, so no `git checkout`, `git clean -fdx`, or stash can reach
production data. Pin it to an absolute path in `.env` on a server:

```bash
DATA_DIR=/home/you/rollcall-data
```

`make up` refuses to start if `DATA_DIR` doesn't exist. Docker would otherwise
create it as an empty root-owned directory and the bot would boot on a blank
database — indistinguishable from total data loss. Run `make migrate-data` to
create it, or to move an existing `./data` deployment across.

Postgres deployments keep their data in the `pgdata` Docker volume instead;
`DATA_DIR` still holds logs and scratch space.

**Webhook mode:** set `WEBHOOK_URL` to switch from long-polling to webhook delivery. Leave unset (default) to use long-polling.

---

## Backups & Recovery

Four layers; the first three are driven from the Makefile. Full walkthrough in
[docs/SETUP.md](docs/SETUP.md#step-6--set-up-backups).

| Layer | What runs | When | Retention |
|---|---|---|---|
| **Local snapshots** | `db-backup` sidecar — `sqlite3 .backup` + gzip into `$DATA_DIR/backups/` | On start, then every `BACKUP_INTERVAL_SECONDS` (default 24h) | `BACKUP_RETENTION_DAYS`, default 7 |
| **Off-site copies** | `backup-sync` sidecar — `rclone copy` to any remote | On start, then hourly | **Forever** — `copy` never deletes, so local pruning doesn't propagate |
| **Staleness alarm** | `make backup-check` | Whenever you run it — put it in cron | Exits 1 if newest is missing, >48h old, or truncated |

| **Dues record** | The bot — each group's whole dues ledger as one CSV: in the group's own chat, in `$DATA_DIR/backups/dues/`, and by email to admins who ask | Chat and email: Sunday evening, with the dues reminder. Folder: a few minutes after money moves | A new file each week; Telegram keeps them all, the folder the last 8 |

**Rebuilding dues from a dues record** (server and backups gone: download the
file from the group's chat, with the bot stopped):

```bash
docker compose run --rm --entrypoint python rollcall-bot /app/scripts/restore_dues_record.py /app/data/dues-record.csv           # what it would add
docker compose run --rm --entrypoint python rollcall-bot /app/scripts/restore_dues_record.py /app/data/dues-record.csv --apply   # add it
```

It adds only what the database is missing, so it also fills the days between an
older backup and the loss. It never changes or removes an entry.

Both sidecars restart with `make up`. `make status` reports snapshot age and
whether off-site sync is actually running.

```bash
make backup-now                       # snapshot on demand
make backup-check                     # cron this: 0 9 * * * cd /path && make -s backup-check
make backup-remote                    # enable off-site sync (needs RCLONE_REMOTE in .env)
make backup-remote-ls                 # proof the off-site copies exist

make restore FILE=<snapshot.db.gz>    # roll back to a local snapshot
make restore-remote                   # fetch the newest off-site snapshot and restore it
```

Restores copy the current database aside as `*.pre-restore-<timestamp>`, clear
stale WAL files, print `integrity_check` and row counts — and deliberately do
**not** start the bot, so you can check the numbers first.

If the database file is lost but an orphaned `-wal` survives,
`scripts/wal_recover.py` rebuilds a database directly from its frames.

> **Postgres:** the snapshot sidecar is SQLite-specific and no-ops on Postgres
> (`make backup-check` says so rather than false-alarming). Schedule `pg_dump`
> instead.

---

## Commands

The tables below cover the most-used commands. The **authoritative, always-current
list** lives in the bot itself — `/help` (user commands), `/help admin`, and
`/help <command>` for a detail card — all rendered from
[`commands_registry.py`](rollCall/commands_registry.py), the single source of truth.

Append `::N` to most commands to target a specific rollcall when multiple are active (e.g. `/in ::2`).

### Core

| Command | Alias | Description |
|---|---|---|
| `/start_roll_call [title]` | `/src` | Start a new roll call |
| `/end_roll_call [::N]` | `/erc` | End rollcall #N |
| `/cancel_roll_call [::N]` | `/xrc` | Cancel a rollcall without recording stats |
| `/repeat` | `/rpt` | Clone the last ended rollcall (title, limit, location, fee) |
| `/rollcalls` | `/r` | List all active rollcalls |
| `/panel [::N]` | | Show inline control panel for rollcall #N |
| `/in [comment] [::N]` | | Mark yourself IN (if someone on the list has your name, you need a Telegram username) |
| `/out [comment] [::N]` | | Mark yourself OUT |
| `/maybe [comment] [::N]` | | Mark yourself MAYBE |
| `/summary [days]` | | Recap of recent sessions (count, avg attendance, top 3) |

### Lists

| Command | Alias | Description |
|---|---|---|
| `/whos_in [::N]` | `/wi` | Show IN list |
| `/whos_out [::N]` | `/wo` | Show OUT list |
| `/whos_maybe [::N]` | `/wm` | Show MAYBE list |
| `/whos_waiting [::N]` | `/ww` | Show waitlist |
| `/teams [::N]` | | Team sheet with buttons — make, reshuffle, move, lock, publish (see **Teams** below) |
| `/teams on\|off` | | Admin: turn teams on or off for the group (off by default) |
| `/lineup [pic] [::N]` | | The teams by position (football: GK/DEF/MID/FWD, subs) or role (cricket: WK/BAT/AR/BOWL); `pic` sends a picture (see **Lineup** below) |
| `/sport [event\|game\|football\|cricket]` | | Admin: what the group does — event (no teams), game (team lists), football (teams on a pitch), cricket (a role per player) |

**Teams** — off by default; an admin turns them on with `/teams on`, `/sport game|football|cricket`, or 🎯 What the group does in the web page's group settings (`/sport event` or `/teams off` turns them off). Then the ⚽ Teams button on the rollcall panel (and the Teams card on the group web page) splits the IN list, guests included, into 2–4 random teams. Anyone can reshuffle or move a player until the teams are locked; changing the number of teams and lock/unlock are admin-only, and teams lock on their own at game time. Moves are silent; 📣 Publish posts the teams to the group with the game's date, time, place, IN count and fee. Someone who drops is taken off with no reshuffle, and the next person IN — by vote, `/sif` or the waitlist, however much later, locked or not — takes that empty spot on the same team; with no empty spot a newcomer joins the smallest team. When the game ends, the summary lists the teams in place of the IN list.

**Lineup** — for groups that set a sport (`/sport football`, or 🎯 What the group does in the web page's group settings) and make 2, 3 or 4 teams. An event or gathering (`/sport event`) has no teams at all. Players per side starts at the IN list split by the number of teams (16 or 17 IN in 2 teams → 8-a-side, 20 IN in 3 → 6-a-side; 4–11) and can be lowered for more subs; each team picks its own formation. With 3 or 4 teams each team's formation gets its own half-pitch; how the teams play (winner stays on, the rest as subs…) is the admin's call. On the group web page, drag players onto spots (or tap a player, then a spot); drop on someone to swap, on Subs to bench them. Teams are placed in order when they're made; someone IN later is a sub, someone who drops leaves an empty spot. Same lock as teams. Publishing asks for 🖼 a picture of the pitch or 📝 text that pastes cleanly into any chat or forum; that, `/lineup` and the web page's 📋 Copy text all show the game's date, time, place, IN count and fee. **Cricket** (`/sport cricket`) has no pitch or formation: each player gets a role — 🧤 wicket-keeper, 🏏 batter, ⭐ all-rounder or 🎯 bowler — from a menu on the web page; `/lineup` lists the teams by role. Partner apps read it at `GET …/rollcalls/by-id/{id}/lineup` and can subscribe to `lineup.published`.

### Event Settings (admin only)

| Command | Alias | Description |
|---|---|---|
| `/set_title title [::N]` | `/st` | Set rollcall title |
| `/set_limit N [::N]` | `/sl` | Set max attendees (enables waitlist) |
| `/set_rollcall_time DD-MM-YYYY H:M [::N]` | `/srt` | Set event date/time (`cancel` to clear) |
| `/set_rollcall_reminder hours [::N]` | `/srr` | Reminder hours before event (`cancel` to clear) |
| `/event_fee amount [::N]` | `/ef` | Set total event fee |
| `/individual_fee [::N]` | `/if` | Show per-person fee split |
| `/location [place] [::N]` | `/loc` | Set the event location (admin); alone, shows where it is or that none is set (anyone) |
| `/remind_before_close hours\|off` | | DM anyone who hasn't voted, this many hours before close |
| `/remind_after_open hours\|off` | | DM anyone who hasn't voted, this many hours after the rollcall opens |

### Proxy Voting (admin only)

For adding non-Telegram members to a rollcall. Proxy names are one word, up to **40 characters**, and must differ from every other name on the list (`Amit-K`, not a second `Amit`).

| Command | Alias | Description |
|---|---|---|
| `/set_in_for name [::N]` | `/sif` | Add proxy member as IN |
| `/set_out_for name [::N]` | `/sof` | Add proxy member as OUT |
| `/set_maybe_for name [::N]` | `/smf` | Add proxy member as MAYBE |

### Templates (admin only)

| Command | Description |
|---|---|
| `/set_template name "Title" [limit=N] [location=X] [fee=X] [offset_days=D] [event_day=weekday] [event_time=HH:MM]` | Save a template (`event_day`/`event_time` set when the rollcall auto-closes). Name max 50 chars. |
| `/templates` | List saved templates (shows schedule status) |
| `/start_template name [extra title]` | Start a rollcall from a template |
| `/delete_template name` | Delete a template |
| `/schedule_template name <weekday> <HH:MM>` | Weekly auto-start (must be before `event_time`) |
| `/schedule_template name <weekday> <HH:MM> biweekly` | Every-2-weeks auto-start |
| `/schedule_template name monthly <day> <HH:MM>` | Monthly auto-start on day N of the month |
| `/schedule_template name off` | Disable auto-start for a template |
| `/schedule_template name` | Show current schedule for a template |
| `/schedules` | View all scheduled templates with inline ☑️ multi-select; tap to check/uncheck, then bulk ⏸ Pause or ▶️ Resume selected |
| `/schedule_once <weekday> <HH:MM> "Title" [limit=N] [location=X] [fee=X] [event_day=X] [event_time=HH:MM] [save_as_template=name]` | One-off auto-start for something that doesn't repeat (a holiday-shifted game, a single meetup) — `<weekday> <HH:MM>` is when it opens, `event_day`/`event_time` is when it auto-closes. No template is kept afterward unless you add `save_as_template=name`. |
| `/cancel_once` | Cancel a pending `/schedule_once` one-off before it opens — lists them with a 🗑 button each (also under 🕐 One-time in `/schedules`); confirms, then tells the group |

### Ghost Tracking (admin only)

| Command | Description |
|---|---|
| `/toggle_ghost_tracking` | Enable or disable no-show tracking |
| `/late_tags [on\|off]` | Tag late players and no-shows after the post-game review, on a GIF from the owner's lists — on unless switched off |
| `/gifs` | **Bot owner only, private chat.** Choose the GIFs for that post — one list for late players and no-shows; each post shows one, picked at random from the switched-on ones. Send the bot a GIF to add it, preview / switch off / remove, or `/gifs add <https link>`. Also on the web home page |
| `/set_absent_limit N` | Set no-show threshold for reconfirmation prompts (default `1`) |
| `/absent_stats` | Show ghost leaderboard |
| `/mark_absent` | Manually mark no-shows from a past session |
| `/clear_absent name` | Clear ghost count for a user |

**How absences are forgiven.** After a rollcall ends the bot asks *"any ghosts?"*. Answering it does
two things: it records the no-shows you select, **and forgives one absence for everyone you don't**.
That second half is easy to miss — skipping the prompt when everybody turned up means nobody gets
credited, so a member who ghosted once can stay flagged indefinitely and keep getting a
reconfirmation prompt on every `/in`.

To stop that, sessions left unanswered for `GHOST_AUTOFORGIVE_DAYS` (default 7) are automatically
treated as *"everyone who was IN attended"*. This can only ever forgive — an unanswered session never
recorded a ghost against anyone. The trade-off is that once a session auto-closes you can no longer
mark no-shows on it, so raise the window if your group reviews late, or set it to `0` to disable.

### Admin Tools

| Command | Description |
|---|---|
| `/delete_user name [::N]` | Remove a user (shows confirmation prompt) |
| `/rename @user New Name` · `/rename Old = New` | ⭐ Change how a member or guest is shown in this group (or reply to them; `off` restores a member's own name) |
| `/split Alex` · `/split Alex = Alex K : 12, 15` | ⭐ One guest name was two people: list their games, then move some to the other |
| `/set_status name <in\|out\|maybe> [::N]` | ⭐ Move a user to a different status (shows confirmation prompt) |
| `/buzz [message] [::N]` | Ping members who haven't voted; 30s rate-limited; pings all known members if no rollcall is active |
| `/audit_log [N]` | ⭐ Show last N admin actions for this chat (default 20) |
| `/api_usage [days]` | ⭐ Partner API usage over 1/7/30/90 days: requests, errors, rate limits per app key, busiest endpoints, webhook deliveries (same as web → Integrations → Usage) |
| `/set_admins` | Enable admin-only mode (group admins only) |
| `/unset_admins` | Disable admin-only mode |

### Dues & Treasury (admin only unless noted)

Enable once with `/enable_dues` — a guided setup card walks through UPI and
penalty tiers. The ledger is **append-only**: corrections are compensating
entries, never deletes, and every money mutation is announced in the chat.

| Command | Alias | Description |
|---|---|---|
| `/settle_dues [subsidy] [::N]` | | Close a game's books — guided flow: penalty panel → confirm card → per-head split with UPI QR |
| `/pick_collector [::N]` | | Pick the collector from a button panel (IN members or any known member); remembers a returning collector's UPI |
| `/set_collector name [paid] [upi] [::N]` | | Typed collector assignment |
| `/mark_late name minutes` / `/mark_ditch name` | | Assess late/no-show penalty by tier |
| `/mark_paid name [amount]` | `/paid` | Record a payment (admin or designated collector; user-scoped panel with no args). A name that fits two people records nothing: use `@username` |
| `/waive` `/reimburse` `/add_adhoc` `/cancel_game_dues` | | Corrections — all as compensating entries |
| `/adjust_dues name amount [reason]` | `/adj` | Add or credit a balance directly — e.g. dues the group was already carrying before it started using the bot. Positive = owes more, negative = credit. Balances only; the fund is untouched |
| `/import_dues [who gets the money]` + one `name amount [reason]` per line | | Dues from before the bot, added to what people owe now. With a person first (`/import_dues @sanat`, or a name and UPI ID: `/import_dues Sanat sanat@upi`) everyone in the list pays them, else Treasury Fund Balance. Shows each balance before and after, and names it doesn't know; nothing is added until you confirm. A line it can't read stops the whole list |
| `/my_dues` | `/md` | Your own balance (everyone); in a private chat, every game with whom to pay, a QR code and "I've paid" |
| `/dues` | | Everything about dues in one message that changes as you tap: settle, who owes, money, settings |
| `/dues_snapshot` / `/dues_export` | `/ds` `/de` | Group snapshot / CSV export |
| `/fund` `/fund_history` `/fund_topup` `/log_expense` | | Group fund (penalties + rounding accumulate here). `/fund_history month`: last month's statement |
| `/dues_record [on\|off\|email]` | | The dues record: one file with every balance and entry, sent with the Sunday dues reminder, to rebuild the dues from if the bot is ever lost |
| `/dues_report weekly\|off` | `/dr` | Auto-post a snapshot every Sunday evening |
| `/new_season` | `/dues_reset` | Season reset — zero all balances via compensating entries, fund carry/zero choice, history preserved |
| `/dues_setup` | | Re-open the guided setup status card |
| `/enable_dues` / `/disable_dues` | | Turn the dues system on or off for this chat |
| `/set_upi vpa@bank` / `/set_treasury_upi vpa@bank` | | Collection VPA / treasury VPA for QR codes |
| `/penalties` `/add_penalty` `/remove_penalty` | | List, create and delete penalty tiers (any number, any names) |
| `/mark_penalty tier name` | | Apply a specific tier by name |
| `/rotate_collector on\|off` | | Rotate the collector automatically between members |
| `/set_round_step N` | | Round per-head amounts to the nearest N (remainder goes to the fund) |
| `/currency [code]` | | Show or set the group's currency (INR default; USD, EUR, GBP… with cents). Only before any money is recorded |
| `/remind_dues` | | One group post tagging everyone who owes, under whom they pay |
| `/dues_nudges on\|off` | | Weekly nudge to members who still owe |

**Dues on each interface** — the same rules and amounts everywhere:

| | Telegram | Web page | API |
|---|---|---|---|
| What I owe, whom to pay, QR, "I've paid" | settled game's post, `/my_dues` | Dues tab | `dues.posted` webhook |
| Who still owes, by person or by game; mark one game paid | "Who still owes" post, `/dues` → Who owes | Manage dues → To do | — |
| Settle a game, penalties, someone else played | `/dues` → Settle | Manage dues → Settle | — |
| Fund, balances | `/dues` → Money | Manage dues → Money | — |
| Dues record, balances as CSV | `/dues_record`, `/dues_export` | Manage dues → Settings → Records | — |

### Web Access

| Command | Alias | Description |
|---|---|---|
| `/weblink` | | Permanent group web page + per-rollcall links (everyone) |
| `/mytoken [off]` | | DM yourself a personal web login code — works even when Telegram is down (everyone) |
| `/weblogin name` | | Admin issues a 7-day single-use login link for a member |

### Info & Stats

| Command | Alias | Description |
|---|---|---|
| `/stats [name\|@user\|group\|top\|bot]` | `/s` | Attendance rate, streaks, IN/OUT/MAYBE counts |
| `/history [N] [page]` | | Paginated ended rollcalls with counts (default 10 per page) |
| `/card` | `/mc` | Shareable match-day card image of the IN list |
| `/calendar` | `/cal`, `/when`, `/w` | One merged view of everything upcoming — active rollcalls closing (or open with no time set), scheduled games, recurring templates |
| `/export_stats` | | CSV of the leaderboard — attendance, ghosts, streaks, one row per member |
| `/recap` | | Your games, streak, last 10 games, most-played-with teammates and dues balance (web: Stats tab) |
| `/weather [::N]` | | Rain forecast for the game's time and location — agreement across ECMWF, GFS, ICON and MET Norway |
| `/version` | `/v` | Show bot version |

### Chat Settings

| Command | Alias | Description |
|---|---|---|
| `/shh` | | Silent mode — suppresses confirmations and list output after each vote |
| `/louder` | | Resume full panel output after votes |
| `/vote_digest [hours\|off]` | | Bundled vote notices — quiet, plus one summary every N hours, only if the list changed |
| `/weather alerts on\|off` | | Post the forecast before games if rain is expected (information only) |
| `/group_health` | | Admin checklist of what needs attention, with the fixing command for each (web: Admin → Group health) |
| `/timezone Region/City` | `/tz` | Set timezone (e.g. `Asia/Kolkata`) |

### Super Admin

| Command | Description |
|---|---|
| `/broadcast "message"` | Send a message to all chats the bot is in |

---

## Architecture

```
RollCall/
├── rollCall/
│   ├── runner.py              # Entry point, health server, webhook/polling setup
│   ├── commands_registry.py   # Single source of truth for every command (menu + /help)
│   ├── handlers/              # Thin Telegram adapters (one file per feature area)
│   ├── services/              # Platform-agnostic business logic (bot + web + REST share this)
│   ├── api/                   # FastAPI REST layer (gated by REST_API_ENABLED)
│   │   ├── main.py            # App factory, mounts routes + static files
│   │   ├── identity.py        # Signed id_token issue/verify for web identity
│   │   ├── routes/            # REST endpoints (rollcalls, votes, web, portal, auth, dues…)
│   │   ├── schemas/           # Pydantic request/response models
│   │   ├── web/               # Group voting SPA (PWA: push, manifest, service worker)
│   │   ├── portal/            # Cross-group user portal SPA
│   │   ├── shared/            # Design tokens + base styles shared across all web surfaces
│   │   ├── index/             # Public landing page
│   │   └── miniapp/           # Telegram Mini App SPA
│   ├── models.py              # RollCall and User data models
│   ├── rollcall_manager.py    # In-memory cache + DB sync layer
│   ├── db.py                  # Database abstraction (SQLite / PostgreSQL)
│   ├── config.py              # Environment variable parsing
│   ├── functions.py           # Shared helpers (timezone, admin checks)
│   ├── check_reminders.py     # Timed reminder, auto-close, and template auto-start scheduler
│   ├── periodic_jobs.py       # Weekly dues nudges/reports, monthly wrap-up & treasury digest
│   ├── exceptions.py          # Custom exception types
│   └── version.json           # Version history
├── tests/                     # Unit tests, fully mocked (1,190+)
├── integration_tests/         # Real-DB + real-handler scenario tests (830+)
├── scripts/smoke_test.py      # Real-import boot check (run before dep bumps / handler refactors)
├── .github/workflows/         # GitHub Actions CI/CD
├── dockerfile
├── docker-compose.yml
└── requirements.txt
```

**Key design decisions:**

- **Service layer** — `services/` is platform-agnostic; the Telegram bot, REST API, and web voting front-end all call the same service functions.
- **Manager pattern** — `RollCallManager` provides an in-memory cache per chat with lazy loading from the database, minimising repeated DB queries.
- **Async throughout** — uses `AsyncTeleBot` (pyTelegramBotAPI) with `asyncio` for non-blocking Telegram API calls and the health check server.
- **Dual DB backend** — the same `db.py` layer supports both SQLite (zero-config) and PostgreSQL (production-scale) via a `DATABASE_URL` environment variable.
- **In-place panel editing** — votes update the panel message rather than posting a new one, keeping the chat clean.
- **Cloudflare Tunnel** — the recommended public-access pattern: a `cloudflared` container (added via `docker-compose.override.yml`, see [Web App](#2-web-app-browser-voting-for-non-telegram-users)) makes an outbound connection to Cloudflare; port 8081 is never opened on the host firewall and the server IP is never exposed.

---

## Development

### Running Tests

```bash
pip install -r requirements.txt
pytest tests/ -v               # unit suite — all external deps mocked, fully offline
pytest integration_tests/ -v   # scenario suite — real SQLite + real handlers, Telegram mocked
python scripts/smoke_test.py   # real-import boot check against pinned deps
```

### Linting

```bash
pip install flake8
flake8 rollCall/ --max-line-length=120
```

### CI/CD

GitHub Actions runs automatically on every push and pull request:

- **Tests** — Python 3.10, 3.11, 3.12
- **Lint** — flake8
- **Docker build** — validates the image builds successfully
- **PR checks** — conventional commit format enforcement and auto-labelling

---

## Deployment

### 1. Traditional Bot (Telegram only)

No extra steps beyond the Quick Start. Long-polling works out of the box with just `TELEGRAM_TOKEN`.

```bash
# .env — minimum required
API_KEY=your-telegram-bot-token
ADMIN1=123456789   # your Telegram user ID (optional)
```

```bash
docker-compose up -d
```

Health check endpoints on port 8080:

| Endpoint | Response |
|---|---|
| `GET /health` | Bot status, username, cache size |
| `GET /ping` | `pong` |

**PostgreSQL** (optional):

```bash
DATABASE_URL=postgresql://user:password@db-host:5432/rollcall docker-compose up -d
```

**Webhook mode** (optional): set `WEBHOOK_URL=https://yourdomain.com/webhook` in `.env`. The bot registers and deregisters the webhook automatically.

---

### 2. Web App (browser voting for non-Telegram users)

Lets anyone vote via a link — no Telegram account required. Works even when Telegram is banned/blocked.

**How it works:**
- Each rollcall panel gets a `🔗 Web:` link appended automatically.
- `/weblink` in any group shows a permanent bookmarkable group URL that never expires.
- Opening the link shows an IN/OUT/MAYBE voting page that auto-refreshes every 30s.

**Setup — Cloudflare Tunnel (recommended, free, hides your server IP):**

`cloudflared` isn't bundled in this repo's `docker-compose.yml` — add it as its own
service via a `docker-compose.override.yml` (Compose merges override files
automatically, no need to edit `docker-compose.yml` itself). It talks to the bot
over the internal Docker network by service name, so port 8081 is never
published to the host or the public internet directly.

> The `Makefile`'s `make up`/`make logs-cf`/`make url` targets front a specific
> maintainer's own tunnel running in a separate private repo — they won't work
> for a fresh clone. Use the steps below instead; `make token`/`make group-token`/
> `make chats` work fine regardless.

**Option A — quick tunnel** (fastest way to try it; URL changes every restart):

```bash
# Step 1 — add to .env
REST_API_ENABLED=true

# Step 2 — add the tunnel as its own service
cat > docker-compose.override.yml <<'EOF'
services:
  cloudflared:
    image: cloudflare/cloudflared:latest
    container_name: rollcall-cloudflared
    restart: unless-stopped
    command: tunnel --no-autoupdate --url http://rollcall-bot:8081
    depends_on:
      - rollcall-bot
EOF

# Step 3 — start everything and read back the generated URL
docker-compose up -d
docker-compose logs cloudflared | grep "trycloudflare.com"
# Paste the URL (e.g. https://abc123.trycloudflare.com) as WEB_BASE_URL in
# .env, then restart:
docker-compose up -d
```

**Option B — named tunnel** (stable domain; needs a free Cloudflare account with your domain added to Cloudflare DNS):

1. Cloudflare dashboard → Zero Trust → Networks → Tunnels → create a tunnel, copy its token.
2. On the tunnel, add a **Public Hostname** pointing to `http://rollcall-bot:8081`.
3. Add to `.env`:
   ```env
   REST_API_ENABLED=true
   WEB_BASE_URL=https://your-chosen-subdomain.yourdomain.com
   CLOUDFLARE_TUNNEL_TOKEN=<token from step 1>
   ```
4. Use the same override file as Option A, but swap the `command` for a token-based run:
   ```yaml
   services:
     cloudflared:
       image: cloudflare/cloudflared:latest
       container_name: rollcall-cloudflared
       restart: unless-stopped
       command: tunnel --no-autoupdate run
       environment:
         - TUNNEL_TOKEN=${CLOUDFLARE_TUNNEL_TOKEN}
       depends_on:
         - rollcall-bot
   ```
5. `docker-compose up -d` — the URL is fixed this time, no log-grepping needed.

**Verify:** open `https://<your-tunnel-url>/web/group/<token>` in a browser. Start a rollcall in your Telegram group — the panel will show a `🔗 Web:` link.

#### Email sign-in (optional)

People without Telegram can sign in with a link sent by email. The option
appears only when `SMTP_HOST`, `SMTP_FROM` and `WEB_BASE_URL` are all set in
`.env`.

**With a mail provider:** set the `SMTP_*` lines in `.env` (see
`.env.example`), then `make up`.

**Through a mail relay container on the same host** (the relay holds the
provider's key, so RollCall needs no login): join the bot to the relay's
Docker network. `docker-compose.override.yml` is ignored by git, so it stays
on your server. If you already have one, add these lines to it instead of
replacing it.

```yaml
# docker-compose.override.yml
services:
  rollcall-bot:
    networks: [default, <relay-network>]
networks:
  <relay-network>:
    external: true
```

```env
# .env -- no TLS is only for a relay on this host's own Docker network
SMTP_HOST=<relay-container-or-alias>
SMTP_PORT=25
SMTP_STARTTLS=false
SMTP_FROM="RollCall <no-reply@yourdomain.com>"
```

Keep `default` in the list: the tunnel and the watchdog reach the bot over it.
Then run `docker compose config -q && make up`. `make restart` is not enough:
it neither reads `.env` again nor joins a new network.

**Verify:** open `/web/` in a private window → **Sign in** → an email option
is there, and the sign-in link arrives (works once, for 15 minutes).

---

### 3. Telegram Mini App (in-app voting via menu button)

Adds a menu button inside Telegram that opens the voting interface directly in-app — no browser switch needed.

**Prerequisites:** same Cloudflare Tunnel URL as the web app (both run on port 8081).

```bash
# Step 1 — add to .env (alongside REST_API_ENABLED and WEB_BASE_URL from above)
MINIAPP_URL=https://<your-tunnel-url>/miniapp/

# Step 2 — restart
docker-compose up -d
```

On startup the bot automatically sets the Telegram menu button to open `MINIAPP_URL`. Members tap the button icon in any group chat to vote.

**Verify:** open your bot in Telegram — a menu button (⊞) should appear in the message bar. Tapping it opens the Mini App.

> If you only want the Mini App but not web voting links in panels, set `MINIAPP_URL` without `WEB_BASE_URL`.

---

### All three active — full `.env` example

```env
# Bot
API_KEY=your-telegram-bot-token
ADMIN1=123456789

# Web App + Mini App
REST_API_ENABLED=true
WEB_BASE_URL=https://abc123.trycloudflare.com
MINIAPP_URL=https://abc123.trycloudflare.com/miniapp/

# Optional
DATABASE_URL=sqlite:////app/data/rollcall.db
STRUCTURED_LOGS=true
```

```bash
docker-compose up -d
```

(Plus whichever `docker-compose.override.yml` from the Cloudflare Tunnel setup above.)

---

## Changelog

See [version.json](rollCall/version.json) for the full version history.

| Version | Highlights |
|---|---|
| **11.4** | One account for Telegram and email, `/rename` and `/split`, `/dues` in one message, dues settled and paid game by game (each with its own address), exact shares to the paisa, a new Dues page on the web, private `/my_dues`, people of one name told apart everywhere, and an "Update now" note in the installed app |
| **11.3** | Reviews (day, week, month, year), late arrivals and no-shows after a game, any currency, a "Who still owes" list, web and Telegram always showing the same |
| **11.2** | Hockey, futsal and basketball lineups, captains, batting order, saved team versions, recent activity, "What's new" on the web |
| **11.1** | ✉️ No Telegram needed — email sign-in (and adding an email to a Telegram account, with merge of duplicates), web-only groups with owner-chosen admins and optional join approval, web push and dues reminders for guests without Telegram, notification emails for people without Telegram, an Account page (change email, sign out everywhere, delete), join / leave / remove for people without Telegram, guided onboarding (landing page, welcome, invite), an invisible human check on guest votes and sign-in emails. Also `/buzz_mute`, partner API (app keys issued under an agreement — partner, IP allowlist, expiry reminders, rotation — signed webhooks, request ids, rate-limit headers, `Idempotency-Key`, usage dashboard + `/api_usage`; number-based REST paths retiring (Sunset 2027-03-01); guide at `/help/api` with an interactive reference), REST rollcalls by permanent id, API-traffic peak on `/health`; `repeat=` never overwrites an existing template Lineup: `/sport football` puts 2–4 teams on a pitch (formations, drag-and-drop, picture or text), `/sport cricket` gives each player a role; `/buzz` skips members added with `/sif @username`; email TLS verified; new app icon. |
| **11.0** | ⚽ Teams — `/teams`, a Teams button on every rollcall and a Teams card on the web: random 2–4 team split, anyone moves players until an admin locks, auto-lock at game time, Publish to the group. Also `/vote_digest`, `/recap`, `/weather` (+ alerts), `/group_health`, inline game sharing; `/when` folded into `/calendar`; buttons scoped to their own group, formula-safe CSV exports |
| **10.0** | Recurring rollcalls (`/src … repeat=weekly`, `/repeat`), `/calendar`, reminder DMs (`/remind_before_close`, `/remind_after_open`), `/export_stats` CSV, a searchable web command reference, admin console fully retired, identity tokens off URLs, and unreviewed sessions auto-forgiving stale ghost prompts. Also `/adjust_dues` + `/import_dues` to backfill dues the group was already carrying before it started using the bot; merge-identity queue that drains to empty (standalone people stay valid merge targets); all dependency CVEs cleared; security headers on every web response; OpenAPI docs closed by default |
| **9.9** | Group web page now does everything the admin console used to — voter management, template creation, deep stats (session history, ghost/response-time leaderboards); admin sign-in matches the portal (Telegram verify, widget, or code); multi-group switcher |
| **9.8** | Security fix — Mini App proxy-vote endpoint enforced admin rights like `/sif`; landing page gained Sign in / Admin links; admin console sign-in via Telegram (no more `/gentoken` token paste); portal Dues tab promoted to its own tab |
| **9.7** | Merge identities — fold a repeated proxy name into a real member/proxy, one tap on the group web page, with retroactive stats/dues/streak/ghost merge and safe unmerge; template delete from web/admin/Telegram; one-time "Schedule → Once" auto-close fix |
| **9.6** | Security & reliability audit — REST API vote/proxy/start-rollcall permission gaps closed; concurrent-mutation locking on 2 more admin actions; silent-failure fixes on 5 commands; DST and monthly-schedule-clamping scheduler bugs fixed |
| **9.5** | Dues season reset (`/new_season` — compensating entries, fund carry/zero choice); dues epoch (games played while dues was off never resurface as unsettled); collector UPI memory with one-tap reuse |
| **9.4** | Panel button fix (critical); pinned settle nudge with Settle-now button; collector picker reaches non-playing members; guided `/enable_dues` setup card + `/dues_setup`; web proxy voting; emoji-grouped command menu; `/mytoken` personal web login codes |
| **9.1–9.3** | 💰 Dues & Treasury — per-head fee split with UPI QR, penalty tiers, waivers, collector flow, group fund, append-only ledger; dues web UI (member card + admin console); weekly dues reports & reminders; Telegram Login Widget; monthly wrap-up card & treasury statement |
| **9.0** | Web platform — permanent group voting page (works when Telegram is down), installable PWA with push notifications, live stats/leaderboard, user portal, Mini App |
| **8.x** | Achievement badges, `/repeat`, `/summary`, `/auto_buzz`, `/xrc` cancel-without-stats, collector rotation, idle re-engagement, REST API with bearer-token auth |
| **7.4** | Auto panel on `/src` and template auto-start; "Ended by" attribution on rollcall end; panel_msg_id persistence fix (was silently broken); `_dm_promoted_real_user` proxy guard at all 5 call sites; debounce cancel on rollcall end; rate limit on panel vote buttons |
| **7.3** | Louder mode fixes — `/sif`/`/sof`/`/smf` acks restored, `/in`/`/maybe` acks added, shh gating for all proxy commands; panel debounce (5 min, non-blocking) in louder mode; panel message ID persisted across restarts; SQLite cursor leak fix |
| **7.2** | Bot freeze fix (TCP session TTL), audit log 2.0 (pagination, 6 new tracked actions, RC name instead of ID), auto-close fix after restart, 12-bug final audit (naive datetime, release_connection on SQLite, schedule columns preserved on template update, panel ID shift after end, and more), `/schedules` multi-select panel |
| **7.1** | Silent Mode hardening — `/shh` suppresses all confirmations and in-place panel edits; reminder loop and auto-close restored after bot restart; ID snapshot fix in auto-close messages |
| **7.0** | Waitlist DMs, admin audit log (`/audit_log`), `/buzz` rate limiting, `/history` pagination, biweekly/monthly template schedules, `/set_status` manual override |
| **6.2** | Bug fixes — bare except cleanup, IN-position reset on re-vote, status validation, per-template auto-start error handling |
| **6.1** | Bug fixes — concurrent `/erc` lock, proxy delete cleans ghost record, proxy ghost events audit trail |
| **6.0** | Code review hardening — background task exceptions surfaced, buzz timeout, duplicate proxy guard, partial template update, improved renumber message |
| **5.9** | Scheduled templates — weekly/biweekly/monthly auto-start per template via `/schedule_template` |
| **5.8** | `/buzz` rework — DB-persisted member list, concurrent membership check, auto-remove leavers |
| **5.7** | In-place panel editing — votes update the panel instead of flooding the chat |
| **5.6** | `/buzz` command — ping unvoted members or all known members |
| **5.5** | Webhook mode, attendance rate + streaks in `/stats`, `/history`, `/delete_user` confirmation, rate limiting |
| **5.4** | Ghost feature fixes — cache key mismatch, panel-end ghost prompt, ghost selections restored on restart |
| **5.0** | Ghost tracking — no-show recording, reconfirmation prompts, leaderboard |
| **4.6** | Bug fixes and security hardening |
| **4.3** | Attendance ordering revamp, stats collection |
| **4.2** | Templates, end confirmation |
| **4.0** | SQLite / PostgreSQL support, major UI/UX overhaul |
| **3.0** | Docker support |
| **2.2** | Multiple Roll Call (MRC) support |

---

## Contributing

Contributions are welcome! Please:

1. Fork the repository and create a feature branch.
2. Follow [Conventional Commits](https://www.conventionalcommits.org/) for commit messages (enforced by CI).
3. Ensure all tests pass (`pytest tests/ -v`).
4. Open a pull request with a clear description of your changes.

Bug reports and feature requests can be filed via [GitHub Issues](../../issues).

---

## License

This project is licensed under the **MIT License** — see [LICENSE](LICENSE) for details.
