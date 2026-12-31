#!/usr/bin/env bash
# Copy the data lake to or from cloud storage (Cloudflare R2 or S3) with rclone.
#   bash deploy/lake.sh push     on your computer, after every `simp data pull`
#   bash deploy/lake.sh pull     on the server
# Lake files never change once written, so only new files are copied.
set -euo pipefail
cd "$(dirname "$0")"

REMOTE="${SIMP_LAKE_REMOTE:-r2:simp-lake}"
FLAGS=(--transfers 16 --checkers 16 --stats-one-line --stats 10s --exclude ".DS_Store" --exclude "_staging/**")

# Files first, then the manifests that list them, then the snapshots that list the manifests.
# If a copy stops half way, no snapshot points at files that are not there yet.
copy_lake() {
  rclone copy "$1" "$2" "${FLAGS[@]}" --exclude "_manifests/**" --exclude "_snapshots/**"
  rclone copy "$1/_manifests" "$2/_manifests" "${FLAGS[@]}"
  rclone copy "$1/_snapshots" "$2/_snapshots" "${FLAGS[@]}"
}

case "${1:-}" in
  push)
    LAKE="${SIMP_LAKE_DIR:-../backend/lake}"
    if [ ! -d "$LAKE/_snapshots" ]; then
      echo "No lake at $LAKE" >&2
      exit 1
    fi
    copy_lake "$LAKE" "$REMOTE"
    ;;
  pull)
    LAKE="${SIMP_LAKE_DIR:-/srv/simp/lake}"
    copy_lake "$REMOTE" "$LAKE"
    docker compose run --rm --no-deps -T api simp data verify-lake
    ;;
  *)
    echo "usage: lake.sh push | pull" >&2
    exit 2
    ;;
esac
