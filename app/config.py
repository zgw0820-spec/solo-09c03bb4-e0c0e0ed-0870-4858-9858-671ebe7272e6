"""Runtime configuration for the merge queue service.

All paths / tuning knobs are overridable through environment variables so the
same image works under Docker Compose and in a local virtualenv.
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field


class Settings(BaseModel):
    #: Local git repository managed by the queue.
    repo_path: Path
    #: JSON file used to persist queue state across restarts.
    state_path: Path
    #: Branch into which accepted candidates are landed.
    base_branch: str = "main"
    #: Maximum number of active queue entries (head + at most one follower).
    max_entries: int = 2
    #: Background polling interval for external ``main`` movement. 0 disables.
    watch_interval: float = 2.0
    #: Number of finished entries retained in the JSON state / API output.
    history_limit: int = Field(default=100, ge=1)
    #: Identity used by ``git commit-tree`` inside the managed repository.
    git_author_name: str = "Merge Queue"
    git_author_email: str = "merge-queue@example.invalid"
    #: After landing, run ``git reset --hard`` in the repo worktree so a
    #: dedicated sample checkout stays coherent with the moved ref.
    #: Disabled by default because it discards uncommitted tracked changes.
    sync_worktree: bool = False


def load_settings() -> Settings:
    repo_raw = os.environ.get("MQ_REPO_PATH", "./sample-repo")
    state_raw = os.environ.get("MQ_STATE_PATH")
    state_path = (
        Path(state_raw).expanduser().resolve()
        if state_raw
        else Path("./.mq-data/state.json").expanduser().resolve()
    )
    return Settings(
        repo_path=Path(repo_raw).expanduser().resolve(),
        state_path=state_path,
        base_branch=os.environ.get("MQ_BASE_BRANCH", "main"),
        max_entries=int(os.environ.get("MQ_MAX_ENTRIES", "2")),
        watch_interval=float(os.environ.get("MQ_WATCH_INTERVAL", "2")),
        history_limit=int(os.environ.get("MQ_HISTORY_LIMIT", "100")),
        git_author_name=os.environ.get("MQ_GIT_AUTHOR_NAME", "Merge Queue"),
        git_author_email=os.environ.get(
            "MQ_GIT_AUTHOR_EMAIL", "merge-queue@example.invalid"
        ),
        sync_worktree=os.environ.get("MQ_SYNC_WORKTREE", "0")
        in ("1", "true", "True", "yes"),
    )
