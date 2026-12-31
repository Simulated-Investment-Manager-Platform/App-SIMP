#!/usr/bin/env bash
# Move the runs from your computer to the server.
#   bash deploy/db.sh dump                on your computer: writes deploy/simp.dump
#   bash deploy/db.sh restore FILE        on the server: REPLACES the server's database with FILE
#
# Two tables are copied without their rows:
#   ledger_entry   13 GB that no page reads
#   users          names on your computer are not GitHub names. Online, "admin" would be whoever
#                  owns github.com/admin. The server creates its users from SIMP_ALLOWED_USERS.
set -euo pipefail
cd "$(dirname "$0")"

case "${1:-}" in
  dump)
    URL="${SIMP_DUMP_URL:-postgresql://simp:simp@127.0.0.1:5432/simp}"
    OUT="${2:-simp.dump}"
    pg_dump "$URL" --format=custom --no-owner --no-privileges \
      --exclude-table-data=ledger_entry --exclude-table-data=users --file "$OUT.part"
    mv "$OUT.part" "$OUT"
    ls -lh "$OUT"
    ;;
  restore)
    FILE="${2:?which file? usage: db.sh restore FILE}"
    BACKUP="${SIMP_BACKUP_DIR:-/srv/simp/backup}"
    if [ ! -s "$FILE" ]; then
      echo "$FILE is missing or empty" >&2
      exit 1
    fi
    if [ "${3:-}" != "--yes" ]; then
      read -r -p "This replaces every run on this server with the ones in $FILE. Type yes: " answer
      [ "$answer" = "yes" ] || exit 1
    fi
    if ! [ "$FILE" -ef "$BACKUP/simp.dump" ]; then
      cp "$FILE" "$BACKUP/simp.dump"
    fi
    docker compose up -d --wait db
    # Check the whole file can be read before touching the current database.
    docker compose exec -T db pg_restore --list /backup/simp.dump >/dev/null
    docker compose stop api worker
    # Load next to the current database and swap at the end, so a failed load loses nothing.
    docker compose exec -T db dropdb -U simp --if-exists simp_new
    docker compose exec -T db createdb -U simp simp_new
    docker compose exec -T db pg_restore -U simp -d simp_new --no-owner --no-privileges --exit-on-error -j 2 /backup/simp.dump
    docker compose exec -T db vacuumdb -U simp -d simp_new --analyze-only --quiet
    docker compose exec -T db dropdb -U simp --force simp
    docker compose exec -T db psql -U simp -d postgres -qc "alter database simp_new rename to simp"
    docker compose run --rm -T api simp db upgrade
    docker compose up -d --wait api
    docker compose up -d worker
    ;;
  *)
    echo "usage: db.sh dump [FILE] | restore FILE [--yes]" >&2
    exit 2
    ;;
esac
