#!/bin/sh
# Restore a dump into a throwaway database, count products, then drop it.
# The live shop_db is not replaced.
set -eu
cd "$(dirname "$0")/.."
dump=${1:?path to a .dump from scripts/backup-db.sh}
user=${POSTGRES_USER:-shop_user}
docker compose exec -T db psql -U "$user" -d postgres -v ON_ERROR_STOP=1 \
  -c "DROP DATABASE IF EXISTS shop_restore_check;" \
  -c "CREATE DATABASE shop_restore_check;"
docker compose exec -T db pg_restore -U "$user" -d shop_restore_check --no-owner --exit-on-error < "$dump"
docker compose exec -T db psql -U "$user" -d shop_restore_check -v ON_ERROR_STOP=1 \
  -c "SELECT count(*) AS products FROM catalog_product;"
docker compose exec -T db psql -U "$user" -d postgres -v ON_ERROR_STOP=1 \
  -c "DROP DATABASE shop_restore_check;"
echo "restore check ok"
