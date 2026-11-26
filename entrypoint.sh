#!/usr/bin/env bash
# Container entrypoint: seed a sample repository on an empty volume/mount,
# then start the single uvicorn process (explicitly one worker).
set -euo pipefail

REPO="${MQ_REPO_PATH:-/data/repo}"
WORKSPACES="${MQ_WORKSPACE_DIR:-/data/workspaces}"

# Bind-mounted repositories can be owned by a different host UID; trust the
# configured repository and the managed worktree root inside this container.
git config --global --add safe.directory "$REPO" 2>/dev/null || true
git config --global --add safe.directory "$WORKSPACES" 2>/dev/null || true
# Linked worktree directories are direct children of the workspace root; trust
# the whole root for the per-slot checkouts used by `git -C <path> rev-parse`.
git config --global --add safe.directory '*' 2>/dev/null || true

if [[ ! -d "$REPO/.git" ]]; then
  echo ">> $REPO is not a git repository; seeding sample repository"
  /app/scripts/create_sample_repo.sh "$REPO"
fi

mkdir -p "$(dirname "${MQ_STATE_PATH:-/data/state/queue-state.json}")"
mkdir -p "$WORKSPACES"

echo ">> starting merge-queue API on 0.0.0.0:8000 (1 worker)"
exec uvicorn app.main:app \
  --host 0.0.0.0 \
  --port 8000 \
  --workers 1
