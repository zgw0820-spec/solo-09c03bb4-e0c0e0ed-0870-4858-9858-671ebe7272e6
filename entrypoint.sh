#!/usr/bin/env bash
# Container entrypoint: seed a sample repository on an empty volume/mount,
# then start the single uvicorn process (explicitly one worker).
set -euo pipefail

REPO="${MQ_REPO_PATH:-/data/repo}"

# Bind-mounted repositories can be owned by a different host UID; trust the
# configured repository inside this single-purpose container.
git config --global --add safe.directory "$REPO" 2>/dev/null || true

if [[ ! -d "$REPO/.git" ]]; then
  echo ">> $REPO is not a git repository; seeding sample repository"
  /app/scripts/create_sample_repo.sh "$REPO"
fi

mkdir -p "$(dirname "${MQ_STATE_PATH:-/data/state/queue-state.json}")"

echo ">> starting merge-queue API on 0.0.0.0:8000 (1 worker)"
exec uvicorn app.main:app \
  --host 0.0.0.0 \
  --port 8000 \
  --workers 1
