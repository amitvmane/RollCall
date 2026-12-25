#!/bin/sh
# Daily SQLite backup with rotation.
#
# Uses the SQLite online-backup API (`.backup`), which is safe to run while the
# bot is writing — unlike `cp`, which can capture a torn mid-write file. The
# backup is gzipped and old ones are pruned.
#
# Env (all optional):
#   BACKUP_DB_PATH          path to the live DB   (default /app/data/rollcall.db)
#   BACKUP_DIR              where backups land     (default /app/data/backups)
#   BACKUP_RETENTION_DAYS   delete backups older than N days (default 7)
#   AUDIT_AFTER_BACKUP      on (default) / off — run scripts/data_audit.py on
#                           the new snapshot; /health reports the result
#   AUDIT_STATE_DIR         where the audit records it (default /app/data/audit-state)
#
# Postgres deployments don't use this — the script no-ops if the DB file is
# absent (e.g. DATABASE_URL points at postgres, or MEMORY_MODE is on).
set -eu

DB_PATH="${BACKUP_DB_PATH:-/app/data/rollcall.db}"
BACKUP_DIR="${BACKUP_DIR:-/app/data/backups}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-7}"

if [ ! -f "$DB_PATH" ]; then
    echo "[backup] no SQLite db at $DB_PATH — nothing to back up (skipping)"
    exit 0
fi

mkdir -p "$BACKUP_DIR"
ts="$(date -u +%Y%m%d-%H%M%S)"
out="$BACKUP_DIR/rollcall-$ts.db"

# Online backup → consistent snapshot even while the bot holds the DB open.
# A failed one is removed: rotation only looks at finished .gz files, so
# half-written snapshots would pile up for good.
sqlite3 -cmd ".timeout 30000" "$DB_PATH" ".backup '$out'" || { rm -f "$out"; exit 1; }
gzip -f "$out"
echo "[backup] wrote ${out}.gz"

# Rotation: drop snapshots older than the retention window.
find "$BACKUP_DIR" -name 'rollcall-*.db.gz' -type f -mtime +"$RETENTION_DAYS" -delete 2>/dev/null || true
echo "[backup] retention: kept last ${RETENTION_DAYS} day(s); current count: $(find "$BACKUP_DIR" -name 'rollcall-*.db.gz' | wc -l | tr -d ' ')"

# Data audit on the snapshot just taken (a temp copy — the snapshot is never
# written). Every group's stats, money, open rollcalls and owners are checked
# against each other, and the append-only ledger against last night's. The
# result lands in AUDIT_STATE_DIR/last.json, which /health turns into
# audit=… and the watchdog into a DM. A failing audit never fails the backup.
if [ "${AUDIT_AFTER_BACKUP:-on}" != "off" ] && [ -f /app/scripts/data_audit.py ]; then
    echo "[backup] data audit on ${out}.gz"
    python3 /app/scripts/data_audit.py "${out}.gz" --quiet \
        --state-dir "${AUDIT_STATE_DIR:-/app/data/audit-state}" \
        || echo "[backup] data audit reported problems (exit $?) — see /health or make data-audit"
fi
