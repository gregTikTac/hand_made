#!/bin/sh
# Custom-format dump of the shop database. Restore check: scripts/restore-check.sh
set -eu
cd "$(dirname "$0")/.."
stamp=$(date +%Y%m%d-%H%M%S)
out=${1:-"./backups/shop-${stamp}.dump"}
mkdir -p "$(dirname "$out")"
docker compose exec -T db pg_dump -U "${POSTGRES_USER:-shop_user}" -d "${POSTGRES_DB:-shop_db}" -Fc > "$out"
echo "$out"
