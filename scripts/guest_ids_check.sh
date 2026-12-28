#!/bin/sh
# Permanent guest ids: would anyone's numbers change? Run on the server, from
# the RollCall folder, while the bot keeps running its own version:
#
#   git fetch origin
#   git show origin/feat/guest-ids:scripts/guest_ids_check.sh | sh
#
# Checks the newest snapshot inside the bot's image: this branch's code and the
# backups are mounted read-only, there is no network, and the work is done on a
# copy inside the container. The checkout, the database and the live bot are
# not touched.
set -eu
[ -f docker-compose.yml ] && [ -d rollCall ] || { echo "Run this from the RollCall folder."; exit 2; }
REF="${GUEST_IDS_REF:-origin/feat/guest-ids}"
BOT=rollcall-bot
DATA="${DATA_DIR:-$(docker inspect "$BOT" --format '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{.Source}}{{end}}{{end}}')}"
newest=$(ls -t "$DATA"/backups/rollcall-*.db.gz 2>/dev/null | head -1)
[ -n "$newest" ] || { echo "No snapshot in $DATA/backups. Run make backup-now first."; exit 2; }
code=$(mktemp -d)
trap 'rm -rf "$code"' EXIT
git archive "$REF" rollCall scripts | tar -x -C "$code"
chmod -R a+rX "$code"
echo "Checking $(basename "$newest") with $(git rev-parse --short "$REF")"
docker run --rm --network none --user "$(id -u):$(id -g)" -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$code:/new:ro" -v "$DATA/backups:/backups:ro" --entrypoint python rollcall-bot:local \
  /new/scripts/guest_ids_check.py "/backups/$(basename "$newest")" "$@"
