#!/usr/bin/env bash
# On the server: get the latest code, rebuild and restart.  bash deploy/update.sh
set -euo pipefail
cd "$(dirname "$0")"

git pull --ff-only
# Every run records the code version. Kept in .env so that restarts and db.sh use it too.
sed -i "s/^SIMP_CODE_VERSION=.*/SIMP_CODE_VERSION=$(git rev-parse HEAD)/" .env
docker compose build api
docker compose up -d --wait db redis
docker compose run --rm -T api simp db upgrade
docker compose up -d --wait api
docker compose up -d
docker image prune -f >/dev/null
docker compose ps
