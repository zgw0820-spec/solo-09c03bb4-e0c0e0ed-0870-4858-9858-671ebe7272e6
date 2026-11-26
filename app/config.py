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
    #: Root directory that holds the fixed test-workspace slots
    #: (``slot-1`` .. ``slot-N``). When None it defaults to
    #: ``state_path.parent / "workspaces"`` so every deployment/test stack
    #: gets an isolated directory.
    workspace_dir: Path | None = None
    #: Number of workspace directories kept for CI test delivery. The
    #: requirement fixes this at two; preparing/cleaning slots count too.
    workspace_slots: int = Field(default=2, ge=1)
    #: Extra delay inside background preparation, for demos/race tests.
    workspace_prep_delay: float = 0.0
    #: How long a claim HTTP call waits for its own preparation before
    #: returning a 503 (the claim keeps preparing and can be polled).
    claim_wait_timeout: float = 120.0

    def resolved_workspace_dir(self) -> Path:
        if self.workspace_dir is not None:
            return self.workspace_dir.expanduser().resolve()
        return self.state_path.expanduser().resolve().parent / "workspaces"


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
        workspace_dir=(
            Path(
                os.environ.get("MQ_WORKSPACE_DIR")
                or os.environ.get("MQ_WORKSPACE_PATH")
                or os.environ.get("MQ_WORKTREE_ROOT")
                or os.environ.get("MQ_WORKTREE_DIR")
            ).expanduser().resolve()
            if (
                os.environ.get("MQ_WORKSPACE_DIR")
                or os.environ.get("MQ_WORKSPACE_PATH")
                or os.environ.get("MQ_WORKTREE_ROOT")
                or os.environ.get("MQ_WORKTREE_DIR")
            )
            else None
        ),
        workspace_slots=int(
            os.environ.get("MQ_WORKSPACE_SLOTS")
            or os.environ.get("MQ_WORKSPACE_COUNT")
            or os.environ.get("MQ_MAX_WORKSPACES")
            or "2"
        ),
        workspace_prep_delay=float(os.environ.get("MQ_WORKSPACE_PREP_DELAY", "0")),
        claim_wait_timeout=float(os.environ.get("MQ_CLAIM_WAIT_TIMEOUT", "120")),
    )
