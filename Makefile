# RollCall — deployment manager
# Run from: ~/RollCallDB/RollCall/
# Usage:    make <target>
#
# The Cloudflare Tunnel is no longer managed by this repo — it now runs as
# part of the blobsystems infra repo (container blobsystems-cloudflared),
# which fronts this bot at the stable domain https://rbot.blobsystems.xyz.
# See ../blobsystems/INFRA_PLAN.md.

COMPOSE  := docker compose
BOT      := rollcall-bot
BACKUP   := db-backup
WATCHDOG := watchdog

# Baked into the image (dockerfile's final layer) so `docker compose logs`
# names exactly what got built — see rollCall/version_info.py. Recomputed on
# every `make` invocation and exported so `build`/`rebuild` (any target that
# passes --build to compose) picks up the CURRENT commit, not whatever was
# checked out the first time these were evaluated. Falls back to "unknown"
# rather than failing make entirely if run outside a git checkout.
GIT_SHA    := $(shell git rev-parse --short HEAD 2>/dev/null || echo unknown)
BUILD_DATE := $(shell date -u +%Y-%m-%dT%H:%M:%SZ)
export GIT_SHA BUILD_DATE

# Services that must come back up together. `make down` stops everything, so
# any target that starts the bot must also restart the backup sidecar —
# otherwise it stays stopped silently and daily snapshots quietly cease.
# The watchdog belongs here, not just in docker-compose.yml. `down` stops
# every service but `up`/`build` only start what is listed here, so a service
# missing from this line gets stopped on the next deploy and silently never
# comes back — the exact trap that left db-backup dead for three weeks. An
# alerting sidecar that is not running is worse than none, because you believe
# you are covered.
SERVICES := $(BOT) $(BACKUP) $(WATCHDOG)

# Read a value from .env, stripping surrounding quotes
_env = $(shell grep -m1 '^$(1)=' .env 2>/dev/null | cut -d= -f2- | tr -d '"' | tr -d "'")

# Host port the health endpoint is published on (matches HEALTH_CHECK_HOST_PORT in .env)
HC_PORT := $(or $(call _env,HEALTH_CHECK_HOST_PORT),8080)

# Public URL for the bot's web app: WEB_BASE_URL from .env, the same value the
# bot itself uses for voting links (production sets its stable blobsystems.xyz
# domain there). No fallback: a default of production's domain made any other
# instance (a test bot, a homelab copy) announce -- and `make notify` DM --
# links to rock's deployment instead of its own.
WEB_URL := $(call _env,WEB_BASE_URL)
NO_WEB_URL := WEB_BASE_URL is not set in .env -- this instance has no public web URL

# Where the database lives on the HOST. Must match DATA_DIR in docker-compose.yml
# (both read it from .env). Defaults outside the git working tree on purpose —
# see the volumes comment in docker-compose.yml for the incident that motivated
# it. Everything inside the container is still /app/data.
DATA_DIR := $(or $(call _env,DATA_DIR),../rollcall-data)
# Host dir holding rclone.conf, mounted read-only into the sync sidecar.
RCLONE_CONFIG_PATH := $(or $(call _env,RCLONE_CONFIG_PATH),$(HOME)/.config/rclone)
DB       := $(DATA_DIR)/rollcall.db
# Which user the containers run as (docker-compose.yml `user:`). 0 = root,
# today's behaviour. Set APP_UID/APP_GID in .env only AFTER `make fix-perms`
# — check-data-dir refuses to start otherwise, because a bot that can't
# write its own database is an outage that looks like a healthy container.
APP_UID := $(or $(call _env,APP_UID),0)
APP_GID := $(or $(call _env,APP_GID),0)

# Postgres deployments have no SQLite file, so the snapshot sidecar no-ops and
# the local-backup targets have nothing to check. Detect it once here so those
# targets can say "not applicable" instead of raising a false alarm.
IS_POSTGRES := $(shell grep -q '^DATABASE_URL=postgres' .env 2>/dev/null && echo yes)

.DEFAULT_GOAL := help

BACKUP_DIR  := $(DATA_DIR)/backups
# make backup-check fails if the newest snapshot is older than this. The
# sidecar snapshots every 24h, so 48 gives one missed cycle of slack before
# it complains.
BACKUP_MAX_AGE_HOURS ?= 48

.PHONY: help up down start stop restart build rebuild logs logs-cf status version ux-walk stats-audit data-audit data-audit-accept year-review-preview deploy-diff deploy url notify token group-token chats \
        backup-now backup-check backup-list backup-remote backup-remote-logs backup-remote-ls \
        migrate-data check-data-dir restore backup-remote-get backup-remote-latest restore-remote \
        up-postgres db-shell db-counts backup-remote-prune backup-remote-size \
        watchdog-logs watchdog-test uninstall

help: ## Show this help
	@printf "\n\033[1mRollCall — deployment manager\033[0m\n"
	@printf "\n\033[4mLIFECYCLE\033[0m\n"
	@printf "  \033[36m%-16s\033[0m %s\n" "make up"      "Start/recreate bot (tunnel is managed by the blobsystems repo)"
	@printf "  \033[36m%-16s\033[0m %s\n" "make down"    "Stop all containers"
	@printf "  \033[36m%-16s\033[0m %s\n" "make start/stop" "Same as up/down (the names deploy tools use)"
	@printf "  \033[36m%-16s\033[0m %s\n" "make restart" "Restart bot (picks up .env changes)"
	@printf "  \033[36m%-16s\033[0m %s\n" "make deploy"  "deploy-diff, ask, build, version -- the way to ship a new commit (YES=1 skips the question)"
	@printf "  \033[36m%-16s\033[0m %s\n" "make build"   "Rebuild bot image and restart"
	@printf "  \033[36m%-16s\033[0m %s\n" "make rebuild" "Clean start: down, rebuild image, up (use after git pull)"
	@printf "  \033[36m%-16s\033[0m %s\n" "make up-postgres" "Start PostgreSQL, wait for it, then start the bot"
	@printf "  \033[36m%-16s\033[0m %s\n" "make uninstall" "Remove containers + networks -- never data or .env (PLAN=1: only show)"
	@printf "\n\033[4mOBSERVABILITY\033[0m\n"
	@printf "  \033[36m%-20s\033[0m %s\n" "make logs"    "Tail bot logs (Ctrl+C to stop)"
	@printf "  \033[36m%-20s\033[0m %s\n" "make logs-cf" "Tail Cloudflare tunnel logs (blobsystems-cloudflared container)"
	@printf "  \033[36m%-20s\033[0m %s\n" "make status"  "Container status + external service reachability"
	@printf "  \033[36m%-20s\033[0m %s\n" "make version" "What is running vs. this checkout (version, commit, build time)"
	@printf "  \033[36m%-20s\033[0m %s\n" "make ux-walk" "Dev only: Telegram transcript + web screenshots of a seeded group"
	@printf "  \033[36m%-20s\033[0m %s\n" "make data-audit" "Check every group's stats, money, rollcalls, owners on the newest backup (read-only copy; runs nightly too)"
	@printf "  \033[36m%-20s\033[0m %s\n" "make year-review-preview" "What each group gets on 1 Jan, numbers re-checked, on the newest backup (sends nothing)"
	@printf "  \033[36m%-20s\033[0m %s\n" "make deploy-diff" "Numbers every group would see change: running commit vs this checkout, on the newest backup"
	@printf "  \033[36m%-20s\033[0m %s\n" "make url"     "Public URL and all group voting links"
	@printf "  \033[36m%-20s\033[0m %s\n" "make notify"  "Send all voting links to Telegram admin"
	@printf "  \033[36m%-20s\033[0m %s\n" "make chats"   "List all known groups with their chat IDs"
	@printf "  \033[36m%-20s\033[0m %s\n" "make db-counts" "Row counts for the main tables (works on SQLite or Postgres)"
	@printf "  \033[36m%-20s\033[0m %s\n" "make db-shell" "Open a SQL shell on whichever DB this deployment uses"
	@printf "  \033[36m%-20s\033[0m %s\n" "make watchdog-logs" "Tail the watchdog (alerting) sidecar"
	@printf "  \033[36m%-20s\033[0m %s\n" "make watchdog-test" "Send a test alert — proves alerts actually reach you"
	@printf "\n\033[4mBACKUPS\033[0m\n"
	@printf "  \033[36m%-20s\033[0m %s\n" "make backup-now"    "Take a snapshot right now"
	@printf "  \033[36m%-20s\033[0m %s\n" "make backup-list"   "List local snapshots, newest last"
	@printf "  \033[36m%-20s\033[0m %s\n" "make backup-check"  "Alarm if newest snapshot is stale (exit 1) — put this in cron"
	@printf "  \033[36m%-20s\033[0m %s\n" "make backup-remote" "Start off-site rclone sync (needs RCLONE_REMOTE in .env)"
	@printf "  \033[36m%-20s\033[0m %s\n" "make backup-remote-logs" "Tail the off-site sync sidecar"
	@printf "  \033[36m%-20s\033[0m %s\n" "make backup-remote-ls" "List what's actually on the remote (proof it works)"
	@printf "  \033[36m%-20s\033[0m %s\n" "make backup-remote-get" "Download one snapshot from the remote  FILE=<name>"
	@printf "  \033[36m%-20s\033[0m %s\n" "make backup-remote-latest" "Print the newest snapshot name on the remote"
	@printf "  \033[36m%-20s\033[0m %s\n" "make backup-remote-size" "How much space the off-site backups use"
	@printf "  \033[36m%-20s\033[0m %s\n" "make backup-remote-prune" "Delete remote snapshots older than REMOTE_RETENTION_DAYS"
	@printf "  \033[36m%-20s\033[0m %s\n" "make restore"       "Restore a snapshot  FILE=<path>  (stops the bot first)"
	@printf "  \033[36m%-20s\033[0m %s\n" "make restore-remote" "Fetch the NEWEST off-site snapshot and restore it"
	@printf "  \033[36m%-20s\033[0m %s\n" "make migrate-data"  "Move the DB out of the git tree into DATA_DIR"
	@printf "    Options:\n"
	@printf "      BACKUP_MAX_AGE_HOURS=N   staleness limit for backup-check  (default: 48)\n"
	@printf "      REMOTE_RETENTION_DAYS=N  age cutoff for backup-remote-prune  (default: 90)\n"
	@printf "      YES=1                    skip the confirm/dry-run on prune and restore-remote\n"
	@printf "    Current DATA_DIR: $(DATA_DIR)\n"
	@printf "\n\033[4mTOKENS\033[0m\n"
	@printf "  \033[36mmake token\033[0m\n"
	@printf "    Issue a \033[1mglobal\033[0m admin token (chat-id 0, all scopes — works across all groups)\n"
	@printf "    Options:\n"
	@printf "      LABEL=\"...\"   Friendly name shown in token listings  (default: \"Admin dashboard\")\n"
	@printf "      DAYS=N        Expire after N days                     (default: never)\n"
	@printf "    Examples:\n"
	@printf "      make token\n"
	@printf "      make token LABEL=\"Dashboard\" DAYS=90\n"
	@printf "\n"
	@printf "  \033[36mmake group-token\033[0m\n"
	@printf "    Issue a token scoped to \033[1mone specific group\033[0m only\n"
	@printf "    Run \033[36mmake chats\033[0m first to find the chat ID of your group\n"
	@printf "    Options:\n"
	@printf "      CHAT=<chat_id>     Required: Telegram chat ID (negative number, e.g. -1001234567890)\n"
	@printf "      SCOPES=read,vote   Comma-separated scopes: read, vote, admin  (default: read,vote)\n"
	@printf "      LABEL=\"...\"        Friendly name\n"
	@printf "      DAYS=N             Expire after N days  (default: never)\n"
	@printf "    Examples:\n"
	@printf "      make group-token CHAT=-1001234567890\n"
	@printf "      make group-token CHAT=-1001234567890 SCOPES=read,vote LABEL=\"Webapp\" DAYS=30\n"
	@printf "\n"

# Docker creates a missing bind-mount source as an empty root-owned directory
# rather than failing, so a wrong or unmigrated DATA_DIR would start the bot on
# a blank database and look identical to catastrophic data loss. Refuse instead.
check-data-dir:
	@if [ ! -d "$(DATA_DIR)" ]; then \
	  echo "❌  DATA_DIR does not exist: $(DATA_DIR)"; \
	  echo "    Docker would create it empty and the bot would boot on a blank DB."; \
	  echo "    Run: make migrate-data"; \
	  exit 1; \
	fi
	@if [ ! -f "$(DB)" ] && [ -f ./data/rollcall.db ]; then \
	  echo "❌  $(DB) is missing, but ./data/rollcall.db still exists."; \
	  echo "    Your database has not been migrated out of the git tree yet."; \
	  echo "    Run: make migrate-data"; \
	  exit 1; \
	fi
	@if [ "$(APP_UID)" != "0" ]; then \
	  bad=$$(find "$(DATA_DIR)" ./logs ! -uid "$(APP_UID)" -print -quit 2>/dev/null); \
	  if [ -n "$$bad" ]; then \
	    echo "❌  APP_UID=$(APP_UID) is set, but $$bad is not owned by it."; \
	    echo "    The bot would start and fail to write its database."; \
	    echo "    Run: make fix-perms   (or remove APP_UID/APP_GID from .env)"; \
	    exit 1; \
	  fi; \
	fi

fix-perms: ## Hand DATA_DIR + ./logs to APP_UID:APP_GID so the containers can run as non-root
	@if [ "$(APP_UID)" = "0" ]; then \
	  echo "APP_UID is not set (containers run as root) — nothing to do."; \
	  echo "To switch: add APP_UID=10001 and APP_GID=10001 to .env, then re-run this."; \
	  exit 0; \
	fi
	@echo "Stopping containers so nothing writes mid-chown..."
	@$(COMPOSE) down
	@mkdir -p ./logs
	sudo chown -R $(APP_UID):$(APP_GID) "$(DATA_DIR)" ./logs
	@echo "✅  Owned by $(APP_UID):$(APP_GID). Now run: make build"

migrate-data: ## Move the database out of the git tree into DATA_DIR (idempotent)
	@echo "DATA_DIR = $(DATA_DIR)"
	@mkdir -p "$(DATA_DIR)/backups"
	@if [ -f "$(DB)" ]; then \
	  echo "✅  already migrated — $(DB) exists ($$(stat -c %s "$(DB)" 2>/dev/null || stat -f %z "$(DB)") bytes)"; \
	elif [ -f ./data/rollcall.db ]; then \
	  echo "Moving ./data/ → $(DATA_DIR)/ (bot must be stopped)"; \
	  $(COMPOSE) stop $(SERVICES) 2>/dev/null || true; \
	  cp -a ./data/rollcall.db "$(DB)"; \
	  [ -d ./data/backups ] && cp -an ./data/backups/. "$(DATA_DIR)/backups/" 2>/dev/null || true; \
	  rm -f ./data/rollcall.db-wal ./data/rollcall.db-shm; \
	  echo "✅  copied. The originals are left in ./data/ — delete them once you've"; \
	  echo "    confirmed the bot is healthy on the new location."; \
	else \
	  echo "✅  fresh install — created empty $(DATA_DIR), bot will initialise the DB"; \
	fi
	@chmod 777 "$(DATA_DIR)" 2>/dev/null || true
	@[ -f "$(DB)" ] && chmod 666 "$(DB)" || true
	@echo ""
	@echo "Pin it explicitly in .env so it never depends on the working directory:"
	@echo "    DATA_DIR=$$(cd "$(DATA_DIR)" && pwd)"

up-postgres: ## Start PostgreSQL, wait for it, then start the bot
	@if ! grep -q '^DATABASE_URL=postgres' .env 2>/dev/null; then \
	  echo "⚠️   .env has no postgres DATABASE_URL — the bot will still use SQLite."; \
	  echo "    Add this line to .env first:"; \
	  echo "    DATABASE_URL=postgresql://rollcall:rollcall@postgres:5432/rollcall"; \
	  echo ""; \
	fi
	@$(COMPOSE) --profile postgres up -d postgres
	@printf "Waiting for Postgres to accept connections"
	@for i in $$(seq 1 30); do \
	  if [ "$$(docker inspect -f '{{.State.Health.Status}}' rollcall-postgres 2>/dev/null)" = "healthy" ]; then \
	    echo " ✅"; break; \
	  fi; \
	  printf "."; sleep 2; \
	  if [ "$$i" = "30" ]; then echo " ❌ timed out"; docker logs --tail 20 rollcall-postgres; exit 1; fi; \
	done
	@$(MAKE) -s up

up: check-data-dir ## Start/recreate bot + backup + watchdog sidecars (tunnel is managed by the blobsystems repo)
	@echo "Starting bot, backup and watchdog sidecars..."
	@$(COMPOSE) up -d --force-recreate $(SERVICES)
	# backup-sync sits behind the backup-remote profile, so a plain `up` skips
	# it while `down` still stops it — the same silent-death trap that left
	# db-backup stopped for three weeks. If the remote is configured, the
	# sidecar is not optional; bring it back every time.
	@if [ -n "$(call _env,RCLONE_REMOTE)" ]; then \
	  echo "Starting off-site sync → $(call _env,RCLONE_REMOTE)"; \
	  $(COMPOSE) --profile backup-remote up -d --no-deps backup-sync; \
	fi
	@echo ""
	@$(MAKE) -s url

down: ## Stop all containers
	$(COMPOSE) down

# start/stop: the names a deploy tool (e.g. the homelab repo's appctl) calls
# every app's lifecycle by. Aliases only -- up/down stay the real targets.
start: up ## Same as up
stop: down ## Same as down

restart: ## Restart bot (picks up .env changes)
	$(COMPOSE) restart $(BOT)
	@echo "Bot restarted"

build: check-data-dir ## Rebuild bot image and restart
	$(COMPOSE) up -d --build $(SERVICES)

rebuild: ## Clean start: stop everything, rebuild image from current code, start bot
	@echo "Stopping containers..."
	@$(COMPOSE) down
	@echo "Rebuilding bot image from current code..."
	@$(COMPOSE) build $(BOT)
	@$(MAKE) up

# FOLLOW=--tail=200 prints recent lines and returns (for a web page or a
# script); the default follows, as before.
FOLLOW ?= -f
logs: ## Tail bot logs (Ctrl+C to stop; FOLLOW=--tail=200 to just print recent lines)
	docker compose logs $(FOLLOW) $(BOT)

logs-cf: ## Tail Cloudflare tunnel logs (blobsystems-cloudflared container)
	docker logs -f blobsystems-cloudflared

watchdog-logs: ## Tail the watchdog (alerting) sidecar
	docker compose logs -f watchdog

# Resolved from .env via _env: make does not read .env at all (only docker
# compose does), so reading $$WATCHDOG_CHAT_ID / $$API_KEY from the shell
# found nothing and this target reported 'not set in .env' for values that
# were plainly set in .env.
WATCHDOG_TARGET := $(or $(call _env,WATCHDOG_CHAT_ID),$(call _env,ADMIN1))
WATCHDOG_TOKEN  := $(call _env,API_KEY)

# The watchdog's one silent failure mode: Telegram does not let a bot open a
# conversation, so if ADMIN1 has never DMed the bot, every alert is accepted by
# this Makefile, accepted by the sidecar, and delivered to nobody. That is the
# same shape of bug the watchdog exists to catch, so prove the path end to end
# rather than waiting for a real outage to test it.
watchdog-test: ## Send a test alert — proves alerts actually reach you
	@set -e; \
	target="$(WATCHDOG_TARGET)"; \
	token="$(WATCHDOG_TOKEN)"; \
	if [ -z "$$target" ]; then \
	  echo "❌  Neither WATCHDOG_CHAT_ID nor ADMIN1 is set in .env — the watchdog has nobody to alert."; \
	  exit 1; \
	fi; \
	if [ -z "$$token" ]; then \
	  echo "❌  API_KEY is not set in .env — cannot reach Telegram to send the test."; \
	  exit 1; \
	fi; \
	echo "→ sending a test alert to chat $$target ..."; \
	resp=$$(curl -s --max-time 20 -X POST \
	  "https://api.telegram.org/bot$$token/sendMessage" \
	  -d "chat_id=$$target" \
	  --data-urlencode "text=🔔 RollCall watchdog test — if you can read this, real alerts will reach you too."); \
	if echo "$$resp" | grep -q '"ok":true'; then \
	  echo "✅  delivered — alerting is wired correctly."; \
	else \
	  echo "❌  NOT delivered. Telegram said:"; echo "    $$resp"; \
	  case "$$resp" in \
	    *'"error_code":401'*) \
	      echo "    → API_KEY in .env is not a valid bot token." ;; \
	    *"chat not found"*) \
	      echo "    → Chat $$target has never messaged this bot, or the id is wrong."; \
	      echo "      Telegram forbids a bot opening a conversation, so open a DM"; \
	      echo "      with the bot, send /start, then re-run this." ;; \
	    *"bot was blocked"*|*'"error_code":403'*) \
	      echo "    → Chat $$target has blocked this bot. Unblock it and re-run." ;; \
	    *) \
	      echo "    → See the description above." ;; \
	  esac; \
	  exit 1; \
	fi

status: ## Show container status + external service reachability
	@echo ""
	@echo "=== Containers ==="
	@$(COMPOSE) ps
	@echo ""
	@echo "=== External Services ==="
	@printf "  Telegram API:     "; \
	curl -sf --max-time 5 https://api.telegram.org > /dev/null 2>&1 \
	  && echo "✅  reachable" \
	  || echo "❌  unreachable (ISP ban or outage)"
	@printf "  Cloudflare:       "; \
	curl -sf --max-time 5 https://www.cloudflare.com > /dev/null 2>&1 \
	  && echo "✅  reachable" \
	  || echo "❌  unreachable"
	@printf "  Tunnel endpoint:  "; \
	if [ -z "$(WEB_URL)" ]; then echo "—   not configured (WEB_BASE_URL unset in .env)"; \
	else curl -sf --max-time 8 "$(WEB_URL)/api/v1/health" > /dev/null 2>&1 \
	  && echo "✅  $(WEB_URL)" \
	  || echo "❌  $(WEB_URL) (unreachable — check blobsystems-cloudflared and blobsystems-nginx on the other repo)"; fi
	@echo ""
	@echo "=== Bot Health ==="
	@HEALTH=$$(curl -sf --max-time 5 http://localhost:$(HC_PORT)/health 2>/dev/null); \
	if [ -z "$$HEALTH" ]; then \
	  echo "  ❌  health endpoint not responding (bot down?)"; \
	else \
	  echo "  $$HEALTH" | fold -s -w 100; \
	fi
	@echo ""
	@echo "=== Backups ==="
	@printf "  "; $(MAKE) -s backup-check || true
	@printf "  off-site:  "; \
	if [ -z "$(call _env,RCLONE_REMOTE)" ]; then \
	  echo "⚠️   not configured — everything lives on this one disk (make backup-remote)"; \
	elif [ -z "$$(docker ps -q -f name=rollcall-backup-sync -f status=running)" ]; then \
	  echo "❌  RCLONE_REMOTE is set but rollcall-backup-sync is NOT running — run: make up"; \
	elif [ ! -f "$(DATA_DIR)/sync-state/last-success" ]; then \
	  echo "❌  sidecar is running but NO copy has ever succeeded — make backup-remote-logs"; \
	else \
	  echo "✅  last successful copy $$(cat $(DATA_DIR)/sync-state/last-success) → $(call _env,RCLONE_REMOTE)"; \
	fi
	@echo ""

# What is actually running, next to what this checkout would build. The bot's
# own image carries its commit and build time (.build_info.json, see
# version_info.py), so this answers "did make build pick up the pull?" without
# reading logs. Exit 1 when the running commit differs from HEAD — scriptable
# after a deploy, like backup-check.
version: ## What is running vs. this checkout (version, commit, build time)
	@HEAD_SHA=$$(git rev-parse --short HEAD 2>/dev/null || echo unknown); \
	DIRTY=$$(git status --porcelain 2>/dev/null | grep -q . && echo " (uncommitted changes)"); \
	REPO_VER=$$(python3 -c "import sys; sys.path.insert(0, 'rollCall'); import version_info as v; print(v.deployed_app_version())" 2>/dev/null || echo unknown); \
	echo ""; \
	echo "=== This checkout ==="; \
	echo "  version:  $$REPO_VER"; \
	echo "  commit:   $$HEAD_SHA$$DIRTY"; \
	echo ""; \
	echo "=== Running ($(BOT)) ==="; \
	RUN=$$(docker exec $(BOT) python -c "import version_info as v; i = v.collect(); print(i['app_version'] + '|' + i['commit'] + '|' + i['built_at'] + '|' + i['python'])" 2>/dev/null); \
	if [ -z "$$RUN" ]; then \
	  echo "  ❌  not running (make up)"; echo ""; exit 1; \
	fi; \
	RUN_VER=$$(echo "$$RUN" | cut -d'|' -f1); RUN_SHA=$$(echo "$$RUN" | cut -d'|' -f2); \
	echo "  version:  $$RUN_VER"; \
	echo "  commit:   $$RUN_SHA"; \
	echo "  built:    $$(echo "$$RUN" | cut -d'|' -f3)"; \
	echo "  python:   $$(echo "$$RUN" | cut -d'|' -f4)"; \
	echo ""; \
	if [ "$$RUN_SHA" = "$$HEAD_SHA" ]; then \
	  echo "  ✅  running = checkout"; echo ""; \
	else \
	  echo "  ⚠️   running $$RUN_SHA, checkout is $$HEAD_SHA — run: make build"; echo ""; exit 1; \
	fi

# Read the product the way a member does: a game night through the real bot
# (transcript) and the real web page (phone screenshots), on a throwaway DB.
# Dev machine only — never on the server.
ux-walk: ## UX walkthrough: Telegram transcript + web screenshots into ./ux-walk
	python3 scripts/ux_walk.py --serve

data-audit: ## Data audit on the newest SQLite snapshot (a temp copy inside the bot container)
	@newest=$$(ls -t $(BACKUP_DIR)/rollcall-*.db.gz 2>/dev/null | head -1); \
	if [ -z "$$newest" ]; then echo "No snapshot in $(BACKUP_DIR)"; exit 1; fi; \
	echo "Auditing $$(basename $$newest)"; \
	docker exec $(BOT) python /app/scripts/data_audit.py /app/data/backups/$$(basename $$newest) $(ARGS)

year-review-preview: ## Dry run of the 1 Jan year in review on the newest snapshot (ARGS="--text --names" to read the posts)
	@newest=$$(ls -t $(BACKUP_DIR)/rollcall-*.db.gz 2>/dev/null | head -1); \
	if [ -z "$$newest" ]; then echo "No snapshot in $(BACKUP_DIR)"; exit 1; fi; \
	docker exec $(BOT) python /app/scripts/year_review_preview.py /app/data/backups/$$(basename $$newest) $(ARGS)

data-audit-accept: ## After checking a reported ledger change (restore/merge): make it the new baseline
	@newest=$$(ls -t $(BACKUP_DIR)/rollcall-*.db.gz 2>/dev/null | head -1); \
	if [ -z "$$newest" ]; then echo "No snapshot in $(BACKUP_DIR)"; exit 1; fi; \
	docker exec $(BOT) python /app/scripts/data_audit.py /app/data/backups/$$(basename $$newest) \
	  --accept-ledger --quiet

stats-audit: ## Old name: the stats part of data-audit
	@$(MAKE) -s data-audit ARGS="--only stats $(ARGS)"

# What every group will SEE change if this checkout replaces what is running.
# Runs the numbers (stats card, leaderboard, group card, dues, fund) twice on
# the newest snapshot -- once with the running commit, once with this checkout
# -- inside the running bot image (no network, read-only mounts, your uid),
# and lists the differences. Expected after a stats/dues fix; anything else is
# a regression found before a member does. Never changes anything.
deploy-diff: ## Numbers every group would see change between the running commit and this checkout
	@if [ -n "$(IS_POSTGRES)" ]; then echo "Postgres deployment: deploy-diff reads SQLite snapshots -- skipped"; exit 0; fi; \
	newest=$$(ls -t $(BACKUP_DIR)/rollcall-*.db.gz 2>/dev/null | head -1); \
	if [ -z "$$newest" ]; then echo "No snapshot in $(BACKUP_DIR) -- no diff (make backup-now to get one)"; exit 0; fi; \
	RUN_SHA=$$(docker exec $(BOT) python -c "import version_info as v; print(v.collect()['commit'])" 2>/dev/null); \
	HEAD_SHA=$$(git rev-parse --short HEAD); \
	if [ -z "$$RUN_SHA" ] || [ "$$RUN_SHA" = "unknown" ]; then \
	  echo "can't tell which commit is running (make version) -- no diff"; exit 0; fi; \
	if [ "$$(git rev-parse $$RUN_SHA 2>/dev/null)" = "$$(git rev-parse HEAD)" ] && \
	   [ -z "$$(git status --porcelain --untracked-files=no -- rollCall scripts)" ]; then \
	  echo "running = checkout ($$HEAD_SHA) -- nothing to compare"; exit 0; fi; \
	git worktree remove --force .deploy-diff/old 2>/dev/null; git worktree prune; \
	mkdir -p .deploy-diff; \
	git worktree add -q --detach .deploy-diff/old $$RUN_SHA || exit 1; \
	echo "Comparing running $$RUN_SHA -> checkout $$HEAD_SHA on $$(basename $$newest)"; \
	docker run --rm --network none --user $$(id -u):$$(id -g) \
	  -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 \
	  -v "$(CURDIR):/new:ro" -v "$(CURDIR)/.deploy-diff/old:/old:ro" \
	  -v "$(abspath $(BACKUP_DIR)):/backups:ro" -v "$(CURDIR)/.deploy-diff:/out" \
	  --entrypoint sh rollcall-bot:local -c "\
	    python /new/scripts/deploy_diff.py dump --code /old/rollCall /backups/$$(basename $$newest) /out/old.json && \
	    python /new/scripts/deploy_diff.py dump --code /new/rollCall /backups/$$(basename $$newest) /out/new.json && \
	    python /new/scripts/deploy_diff.py compare /out/old.json /out/new.json $(ARGS)"; \
	rc=$$?; git worktree remove --force .deploy-diff/old; exit $$rc

# The way to ship: see what changes, decide, build, confirm what runs.
deploy: check-data-dir ## deploy-diff, ask, build, version (YES=1 skips the question)
	@$(MAKE) -s deploy-diff || { \
	  echo ""; echo "!! deploy-diff could not run (above) -- the numbers were NOT compared."; \
	  echo "!! (A new dependency makes the new code fail to import in the running image.)"; \
	  if [ "$(YES)" = "1" ]; then echo "YES=1 given, but the check failed -- not deploying."; exit 1; fi; }
	@if [ "$(YES)" != "1" ]; then \
	  printf "\nDeploy this checkout? [y/N] "; read ans; \
	  case "$$ans" in y|Y|yes) ;; *) echo "Not deployed."; exit 1;; esac; \
	fi
	@$(MAKE) -s build
	@$(MAKE) -s version

db-shell: ## Open a SQL shell on whichever database this deployment uses
	@if [ -n "$(IS_POSTGRES)" ]; then \
	  $(COMPOSE) --profile postgres exec postgres \
	    psql -U "$(or $(call _env,POSTGRES_USER),rollcall)" -d "$(or $(call _env,POSTGRES_DB),rollcall)"; \
	else \
	  echo "SQLite: $(DB)"; sqlite3 "$(DB)"; \
	fi

db-counts: ## Row counts for the main tables — quick "is my setup working" check
	@if [ -n "$(IS_POSTGRES)" ]; then \
	  $(COMPOSE) --profile postgres exec -T postgres \
	    psql -U "$(or $(call _env,POSTGRES_USER),rollcall)" -d "$(or $(call _env,POSTGRES_DB),rollcall)" -c \
	    "select 'users' t, count(*) from users union all select 'rollcalls', count(*) from rollcalls union all select 'chats', count(*) from chats union all select 'dues_entries', count(*) from dues_entries union all select 'fund_transactions', count(*) from fund_transactions;"; \
	else \
	  sqlite3 "$(DB)" \
	    'select "users", count(*) from users union all select "rollcalls", count(*) from rollcalls union all select "chats", count(*) from chats union all select "dues_entries", count(*) from dues_entries union all select "fund_transactions", count(*) from fund_transactions;'; \
	fi

backup-now: ## Take a snapshot immediately (does not wait for the 24h cycle)
	@$(COMPOSE) exec $(BACKUP) /app/scripts/backup_db.sh

backup-list: ## List local snapshots, newest last
	@ls -ltr $(BACKUP_DIR)/rollcall-*.db.gz 2>/dev/null || echo "no snapshots in $(BACKUP_DIR)"

# Exits non-zero when the newest snapshot is stale or missing, so cron mails
# you / a monitor alerts. The silent failure this guards against is real: the
# db-backup sidecar sat stopped from 2026-08-03 to 2026-08-24 without emitting
# a single signal, and was three weeks stale at the moment it was needed.
backup-check: ## Verify a recent snapshot exists (exit 1 if stale) — run from cron
	# One shell for the whole check: `exit` in a make recipe only ends that
	# line's shell, so an early return has to live in the same invocation as
	# everything it is short-circuiting.
	@if [ -n "$(IS_POSTGRES)" ]; then \
	  echo "ℹ️   Postgres deployment — SQLite snapshots not applicable (use pg_dump)"; \
	  exit 0; \
	fi; \
	newest=$$(ls -t $(BACKUP_DIR)/rollcall-*.db.gz 2>/dev/null | head -1); \
	if [ -z "$$newest" ]; then \
	  echo "❌  BACKUP MISSING — no snapshots at all in $(BACKUP_DIR)"; \
	  $(COMPOSE) ps $(BACKUP); \
	  exit 1; \
	fi; \
	mtime=$$(stat -c %Y "$$newest" 2>/dev/null || stat -f %m "$$newest"); \
	size=$$(stat -c %s "$$newest" 2>/dev/null || stat -f %z "$$newest"); \
	age_h=$$(( ( $$(date +%s) - $$mtime ) / 3600 )); \
	if [ "$$size" -lt 1024 ]; then \
	  echo "❌  BACKUP CORRUPT — newest snapshot is only $$size bytes: $$newest"; \
	  exit 1; \
	fi; \
	if [ "$$age_h" -ge "$(BACKUP_MAX_AGE_HOURS)" ]; then \
	  echo "❌  BACKUP STALE — newest is $${age_h}h old (limit $(BACKUP_MAX_AGE_HOURS)h): $$newest"; \
	  echo "    the db-backup sidecar is probably not running:"; \
	  $(COMPOSE) ps $(BACKUP); \
	  exit 1; \
	fi; \
	echo "✅  backup ok — $${age_h}h old, $$size bytes: $$newest"

# Remote retention is OFF by default and stays that way: the sidecar uses
# `rclone copy`, never `sync`, precisely so local 7-day pruning can't reach the
# off-site history. This target is the deliberate, manual exception.
#
# Safe to delete old snapshots because each one is a FULL database image, not
# an increment — the newest snapshot already contains the entire append-only
# dues/fund ledger. Retention limits how far back you can rewind, not what data
# you hold. Dry-run unless YES=1.
REMOTE_RETENTION_DAYS ?= 90

backup-remote-prune: ## Delete remote snapshots older than REMOTE_RETENTION_DAYS (dry-run unless YES=1)
	@if [ -z "$(call _env,RCLONE_REMOTE)" ]; then \
	  echo "❌  RCLONE_REMOTE is not set in .env"; exit 1; fi
	@remaining=$$(docker run --rm -v "$(RCLONE_CONFIG_PATH):/config/rclone:ro" rclone/rclone \
	   lsf --files-only --include 'rollcall-*.db.gz' --max-age $(REMOTE_RETENTION_DAYS)d \
	   "$(call _env,RCLONE_REMOTE)" --config /config/rclone/rclone.conf 2>/dev/null | wc -l | tr -d ' '); \
	if [ "$$remaining" = "0" ]; then \
	  echo "❌  refusing to prune — nothing on the remote is NEWER than $(REMOTE_RETENTION_DAYS)d."; \
	  echo "    That would delete every off-site copy you have."; \
	  exit 1; \
	fi; \
	echo "$$remaining snapshot(s) newer than $(REMOTE_RETENTION_DAYS)d will be kept."
	@if [ -z "$(YES)" ]; then \
	  echo "DRY RUN — would delete (re-run with YES=1 to apply):"; \
	  docker run --rm -v "$(RCLONE_CONFIG_PATH):/config/rclone:ro" rclone/rclone \
	    delete --dry-run --min-age $(REMOTE_RETENTION_DAYS)d --include 'rollcall-*.db.gz' \
	    "$(call _env,RCLONE_REMOTE)" --config /config/rclone/rclone.conf; \
	else \
	  docker run --rm -v "$(RCLONE_CONFIG_PATH):/config/rclone:ro" rclone/rclone \
	    delete --min-age $(REMOTE_RETENTION_DAYS)d --include 'rollcall-*.db.gz' \
	    "$(call _env,RCLONE_REMOTE)" --config /config/rclone/rclone.conf; \
	  echo "✅  pruned. Remaining:"; $(MAKE) -s backup-remote-ls; \
	fi

backup-remote-size: ## How much space the off-site backups use
	@if [ -z "$(call _env,RCLONE_REMOTE)" ]; then \
	  echo "❌  RCLONE_REMOTE is not set in .env"; exit 1; fi
	@docker run --rm -v "$(RCLONE_CONFIG_PATH):/config/rclone:ro" rclone/rclone \
	  size "$(call _env,RCLONE_REMOTE)" --config /config/rclone/rclone.conf

backup-remote: ## Start the off-site rclone sync sidecar (needs RCLONE_REMOTE in .env)
	@if [ -z "$(call _env,RCLONE_REMOTE)" ]; then \
	  echo "❌  RCLONE_REMOTE is not set in .env"; \
	  echo "    1. mkdir -p $(RCLONE_CONFIG_PATH)"; \
	  echo "    2. docker run --rm -it -v $(RCLONE_CONFIG_PATH):/config/rclone \\"; \
	  echo "         rclone/rclone config --config /config/rclone/rclone.conf"; \
	  echo "       (the remote's NAME is what goes before the colon below —"; \
	  echo "        name it 'b2', not 'storage b2')"; \
	  echo "       (for B2, 'account' is the keyID — the ~25-char string, NOT"; \
	  echo "        the friendly name you gave the key. Wrong value => 401)"; \
	  echo "    3. sudo chown -R \$$(id -un): $(RCLONE_CONFIG_PATH)   # docker wrote it as root"; \
	  echo "    4. echo 'RCLONE_REMOTE=b2:rollcall-backups' >> .env"; \
	  echo "    5. make backup-remote"; \
	  exit 1; \
	fi
	@echo "Starting off-site sync → $(call _env,RCLONE_REMOTE)"
	# --no-deps: backup-sync depends_on db-backup, which in turn depends_on the
	# bot, so without this compose recreates the running bot — a pointless
	# production restart just to start a backup sidecar. `make up` is what owns
	# starting those two.
	@$(COMPOSE) --profile backup-remote up -d --no-deps backup-sync
	@echo "Verify with: make backup-remote-logs"

backup-remote-logs: ## Tail the off-site sync sidecar
	@docker logs -f rollcall-backup-sync

# Snapshot names are rollcall-YYYYmmdd-HHMMSS.db.gz in UTC, so a plain
# lexicographic sort is a chronological sort. That's deliberately preferred
# over the remote's modification times, which reflect when rclone uploaded a
# file rather than when the snapshot was actually taken.
_remote_latest = docker run --rm -v "$(RCLONE_CONFIG_PATH):/config/rclone:ro" rclone/rclone \
	  lsf --files-only --include 'rollcall-*.db.gz' "$(call _env,RCLONE_REMOTE)" \
	  --config /config/rclone/rclone.conf 2>/dev/null | sort | tail -1

backup-remote-latest: ## Print the newest snapshot name on the remote
	@if [ -z "$(call _env,RCLONE_REMOTE)" ]; then \
	  echo "❌  RCLONE_REMOTE is not set in .env"; exit 1; fi
	@newest=$$($(_remote_latest)); \
	if [ -z "$$newest" ]; then \
	  echo "❌  no rollcall-*.db.gz found on $(call _env,RCLONE_REMOTE)"; exit 1; \
	fi; \
	echo "$$newest"

restore-remote: ## Download the NEWEST off-site snapshot and restore it (YES=1 to skip prompt)
	@if [ -z "$(call _env,RCLONE_REMOTE)" ]; then \
	  echo "❌  RCLONE_REMOTE is not set in .env"; exit 1; fi
	@newest=$$($(_remote_latest)); \
	if [ -z "$$newest" ]; then \
	  echo "❌  no rollcall-*.db.gz found on $(call _env,RCLONE_REMOTE)"; exit 1; \
	fi; \
	echo "Newest off-site snapshot: $$newest"; \
	if [ -z "$(YES)" ]; then \
	  printf "Restore it over %s? [y/N] " "$(DB)"; \
	  read ans; case "$$ans" in y|Y|yes|YES) ;; *) echo "aborted"; exit 1 ;; esac; \
	fi; \
	$(MAKE) -s backup-remote-get FILE="$$newest" DEST="$(BACKUP_DIR)" && \
	$(MAKE) -s restore FILE="$(BACKUP_DIR)/$$newest" YES=1

restore: ## Restore a snapshot: make restore FILE=<path-to-.db.gz>
	@if [ -z "$(FILE)" ]; then \
	  echo "❌  usage: make restore FILE=<snapshot>"; \
	  echo ""; \
	  echo "Available local snapshots:"; \
	  $(MAKE) -s backup-list; \
	  echo ""; \
	  echo "To restore one from off-site first: make backup-remote-get FILE=<name>"; \
	  exit 1; \
	fi
	@if [ ! -f "$(FILE)" ]; then echo "❌  no such file: $(FILE)"; exit 1; fi
	@echo "Restoring $(FILE) → $(DB)"
	@echo "(the current database is copied to *.pre-restore-* first)"
	@$(COMPOSE) stop $(SERVICES)
	@DATA_DIR="$(DATA_DIR)" ./scripts/restore_db.sh "$(FILE)"
	@echo ""
	@printf "integrity_check: "; sqlite3 "$(DB)" 'PRAGMA integrity_check;'
	@sqlite3 "$(DB)" 'select "  users="||count(*) from users;' 2>/dev/null || true
	@echo ""
	@echo "If that says 'ok' and the counts look right:  make up"

backup-remote-get: ## Download one snapshot from the remote: make backup-remote-get FILE=<name> [DEST=<dir>]
	@if [ -z "$(FILE)" ]; then \
	  echo "❌  usage: make backup-remote-get FILE=<name-from-backup-remote-ls> [DEST=<dir>]"; exit 1; \
	fi
	@dest="$(or $(DEST),.)"; mkdir -p "$$dest"; \
	docker run --rm -v "$(RCLONE_CONFIG_PATH):/config/rclone:ro" \
	  -v "$$(cd "$$dest" && pwd):/out" \
	  --user "$$(id -u):$$(id -g)" \
	  rclone/rclone copy "$(call _env,RCLONE_REMOTE)/$(FILE)" /out \
	  --config /config/rclone/rclone.conf; \
	echo "✅  downloaded $$dest/$(FILE)"; \
	[ -n "$(DEST)" ] || echo "   restore with: make restore FILE=./$(FILE)"

# An off-site backup you haven't listed is an off-site backup you don't have.
# Uses the sidecar's own image so there's nothing to install on the host.
backup-remote-ls: ## List what's actually on the remote (the real proof it works)
	@if [ -z "$(call _env,RCLONE_REMOTE)" ]; then \
	  echo "❌  RCLONE_REMOTE is not set in .env — run: make backup-remote"; exit 1; \
	fi
	@echo "Listing $(call _env,RCLONE_REMOTE) ..."
	@docker run --rm -v "$(RCLONE_CONFIG_PATH):/config/rclone:ro" rclone/rclone \
	  ls "$(call _env,RCLONE_REMOTE)" --config /config/rclone/rclone.conf \
	  || { echo "❌  could not list the remote — check 'make backup-remote-logs'"; exit 1; }

url: ## Show public URL and all group voting links
	@URL="$(WEB_URL)"; \
	if [ -z "$$URL" ]; then echo "$(NO_WEB_URL)."; exit 0; fi; \
	echo "Public URL: $$URL"; \
	echo "API docs:   $$URL/api/docs"; \
	echo ""; \
	echo "Group voting links:"; \
	sqlite3 $(DB) \
	  "SELECT chat_id, group_web_token FROM chats WHERE group_web_token IS NOT NULL;" \
	  2>/dev/null | \
	while IFS='|' read -r cid tok; do \
	  printf "  Chat %-22s %s\n" "$$cid:" "$$URL/web/group/$$tok"; \
	done; \
	echo ""

token: ## Issue a global admin API token. Usage: make token [LABEL="my label"] [DAYS=90]
	@LABEL=$${LABEL:-"Admin dashboard"}; \
	EXTRA=""; \
	if [ -n "$$DAYS" ]; then EXTRA="--expires-days $$DAYS"; fi; \
	docker exec $(BOT) python /app/scripts/issue_api_token.py \
	  --chat-id 0 \
	  --scopes read,vote,admin \
	  --label "$$LABEL" $$EXTRA

group-token: ## Issue a token scoped to one group. Usage: make group-token CHAT=<chat_id> [SCOPES=read,vote] [LABEL="..."] [DAYS=N]
	@if [ -z "$(CHAT)" ]; then \
	  echo "ERROR: CHAT is required. Run 'make chats' to list group IDs."; \
	  echo "Usage: make group-token CHAT=-1001234567890 [SCOPES=read,vote] [LABEL=\"...\"] [DAYS=N]"; \
	  exit 1; \
	fi; \
	SCOPES_VAL=$${SCOPES:-"read,vote"}; \
	LABEL_VAL=$${LABEL:-""}; \
	EXTRA=""; \
	if [ -n "$$DAYS" ]; then EXTRA="--expires-days $$DAYS"; fi; \
	LABEL_ARG=""; \
	if [ -n "$$LABEL_VAL" ]; then LABEL_ARG="--label \"$$LABEL_VAL\""; fi; \
	docker exec $(BOT) python /app/scripts/issue_api_token.py \
	  --chat-id $(CHAT) \
	  --scopes "$$SCOPES_VAL" \
	  $$LABEL_ARG $$EXTRA

chats: ## List all known groups with chat IDs (use these with make group-token)
	@echo ""
	@echo "Known groups:"
	@sqlite3 $(DB) \
	  "SELECT chat_id, COALESCE(group_name, '(no name)') FROM chats ORDER BY group_name;" \
	  2>/dev/null | \
	while IFS='|' read -r cid name; do \
	  printf "  %-30s %s\n" "$$name" "$$cid"; \
	done
	@echo ""

notify: ## Send all voting links to Telegram admin (safe to run when banned — prints links if unreachable)
	@URL="$(WEB_URL)"; \
	if [ -z "$$URL" ]; then echo "$(NO_WEB_URL); not sending links." >&2; exit 1; fi; \
	API_KEY=$$(grep -m1 '^API_KEY=' .env | cut -d= -f2- | tr -d '"' | tr -d "'"); \
	ADMIN1=$$(grep -m1 '^ADMIN1=' .env | cut -d= -f2- | tr -d '"' | tr -d "'"); \
	LINKS=$$(sqlite3 $(DB) \
	  "SELECT chat_id, group_web_token FROM chats WHERE group_web_token IS NOT NULL;" \
	  2>/dev/null | \
	  while IFS='|' read -r cid tok; do \
	    echo "Chat $$cid: $$URL/web/group/$$tok"; \
	  done); \
	echo "Voting links:"; \
	echo "$$LINKS"; \
	echo ""; \
	curl -sf --max-time 10 \
	  "https://api.telegram.org/bot$$API_KEY/sendMessage" \
	  -d "chat_id=$$ADMIN1" \
	  --data-urlencode "text=🔗 Web voting links:%0A%0A$$LINKS%0A%0AOpen your group link to vote." > /dev/null \
	  && echo "Sent to Telegram admin ($$ADMIN1)" \
	  || echo "(Telegram unreachable — share the links above manually)"

uninstall: ## Remove this app's containers and networks -- never its data or .env (PLAN=1: only show; REMOVE_IMAGES=1: images too)
	@COMPOSE="$(COMPOSE) --profile postgres --profile backup-remote" DATA_KEY=DATA_DIR DATA_DEFAULT="../rollcall-data" ENV_FILE=".env" \
	  PLAN="$(PLAN)" CONFIRM="$(CONFIRM)" REMOVE_IMAGES="$(REMOVE_IMAGES)" scripts/uninstall.sh
