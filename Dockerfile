FROM python:3.11-slim

# git provides merge-tree/commit-tree/update-ref used by the queue engine;
# curl is only used by the container healthcheck.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh scripts/create_sample_repo.sh \
    && mkdir -p /data/repo /data/state /data/workspaces

# Sensible defaults for the Compose deployment.
ENV MQ_REPO_PATH=/data/repo \
    MQ_STATE_PATH=/data/state/queue-state.json \
    MQ_WORKSPACE_DIR=/data/workspaces \
    MQ_WORKSPACE_SLOTS=2 \
    MQ_BASE_BRANCH=main \
    MQ_MAX_ENTRIES=2 \
    MQ_WATCH_INTERVAL=2 \
    MQ_SYNC_WORKTREE=1 \
    PYTHONUNBUFFERED=1

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=10 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
