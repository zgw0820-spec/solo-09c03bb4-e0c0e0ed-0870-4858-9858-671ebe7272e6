"""FastAPI application exposing the merge queue and CI callback API."""

from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from .config import Settings, load_settings
from .models import (
    ClaimRequest,
    EnqueueRequest,
    ReportRequest,
    ReturnRequest,
    TaskClaimRequest,
)
from .queue import MergeQueue, QueueError
from .workspaces import ClaimIdRequiredError, WorkspaceManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("merge_queue.api")


def create_app(
    settings: Settings | None = None,
    queue: MergeQueue | None = None,
    workspaces: WorkspaceManager | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    q = queue or MergeQueue(settings)
    ws = workspaces or WorkspaceManager(settings, q)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Claims are run-scoped; clear fixed slot dirs left by a prior run.
        try:
            ws.reset_for_run()
        except Exception:  # pragma: no cover - defensive
            logger.exception("workspace reset failed during startup")
        stop = threading.Event()
        watcher: threading.Thread | None = None
        interval = settings.watch_interval
        if interval > 0:

            def _watch() -> None:
                # Lazy sync also happens on every API call; this thread only
                # makes external main movement observable without a poke.
                while not stop.wait(interval):
                    try:
                        q.sync()
                    except Exception:  # pragma: no cover - defensive
                        logger.exception("background sync failed")

            watcher = threading.Thread(
                target=_watch, name="mq-main-watcher", daemon=True
            )
            watcher.start()
        app.state.queue = q
        app.state.workspaces = ws
        try:
            yield
        finally:
            stop.set()

    app = FastAPI(
        title="Local Git Merge Queue",
        version="1.0.0",
        description=(
            "Two-slot speculative merge queue for a local Git repository. "
            "Head candidate is based on main; the second candidate is stacked "
            "on the head candidate and can be tested early."
        ),
        lifespan=lifespan,
    )
    app.state.queue = q
    app.state.workspaces = ws
    # Convenience aliases for alternate naming conventions.
    app.state.workspace_manager = ws
    app.state.pool = ws
    app.state.claim_manager = ws
    try:
        q.workspace_manager = ws
    except Exception:  # pragma: no cover - attribute attachment is best effort
        pass
    app.state.settings = settings

    # -- error mapping ------------------------------------------------------ #

    @app.exception_handler(QueueError)
    async def queue_error_handler(_: Request, exc: QueueError) -> JSONResponse:
        detail: dict[str, Any] = {"code": exc.code, "message": exc.message}
        detail.update(exc.extra)
        return JSONResponse(status_code=exc.status_code, content={"detail": detail})

    # -- meta --------------------------------------------------------------- #

    @app.get("/", tags=["meta"])
    def root() -> dict[str, str]:
        return {
            "service": "merge-queue",
            "docs": "/docs",
            "endpoints": (
                "POST /enqueue | GET /queue | POST /sync | "
                "GET /ci/tasks | POST /ci/report | "
                "POST /claim | POST /claims/{claim_id}/return | "
                "GET /workspaces"
            ),
        }

    @app.get("/health", tags=["meta"])
    def health() -> dict[str, Any]:
        repo_ok = q.git.is_git_repo()
        main_sha = q.git.main_sha() if repo_ok else None
        ws_snap = ws.snapshot()
        return {
            "status": "ok" if repo_ok and main_sha else "degraded",
            "repo_path": str(settings.repo_path),
            "repo_ready": bool(repo_ok and main_sha),
            "base_branch": settings.base_branch,
            "main_sha": main_sha,
            "workspace_capacity": ws_snap["capacity"],
            "workspace_occupied": ws_snap["occupied"],
            "workspace_free": ws_snap["free"],
        }

    # -- queue -------------------------------------------------------------- #

    @app.post("/enqueue", status_code=201, tags=["queue"])
    def enqueue(body: EnqueueRequest) -> dict[str, Any]:
        return q.enqueue(body.sha)

    @app.get("/queue", tags=["queue"])
    def get_queue() -> dict[str, Any]:
        return q.snapshot()

    @app.post("/sync", tags=["queue"])
    def sync_queue() -> dict[str, Any]:
        return q.sync()

    @app.get("/entries/{entry_id}", tags=["queue"])
    def get_entry(entry_id: str) -> dict[str, Any]:
        return q.get_entry(entry_id).model_dump(mode="json")

    # -- CI contract -------------------------------------------------------- #

    @app.get("/ci/tasks", tags=["ci"])
    def ci_tasks(
        pending: bool = Query(
            default=False,
            description="When true, only candidates still awaiting a report.",
        ),
    ) -> dict[str, Any]:
        """List current test tasks with the (test_id, candidate_sha) pair."""
        tasks = q.ci_tasks(pending_only=pending)
        return {"count": len(tasks), "tasks": tasks}

    @app.get("/ci/tasks/{test_id}", tags=["ci"])
    def ci_task(test_id: str) -> dict[str, Any]:
        return q.ci_task(test_id)

    @app.post("/ci/report", tags=["ci"])
    def ci_report(body: ReportRequest) -> dict[str, Any]:
        """CI reports outcome using BOTH test_id and candidate_sha."""
        return q.submit_report(
            test_id=body.test_id,
            candidate_sha=body.candidate_sha,
            result=body.result,
            note=body.note,
        )

    # -- workspace claim / return ------------------------------------------ #
    # Several path aliases are registered on the same handlers so the API is
    # callable under both action-style (/ci/claim, /return) and REST-style
    # (/claims, /claims/{id}/return) conventions.

    def _do_claim(body: ClaimRequest, wait_override: bool | None = None) -> JSONResponse:
        wait = body.wait if wait_override is None else wait_override
        status_hint, rec, created = ws.submit_claim(
            request_id=body.request_id,
            test_id=body.test_id,
            candidate_sha=body.candidate_sha,
            wait=wait,
        )
        payload = ws.payload(rec, replay=not created)
        payload["created"] = created
        # Synchronous successful claims answer 200 (FastAPI/action convention
        # used by /ci/report); explicit wait=false gets 202.
        return JSONResponse(status_code=status_hint, content=payload)

    @app.post("/claim", tags=["workspaces"])
    @app.post("/claims", tags=["workspaces"])
    @app.post("/ci/claim", tags=["workspaces"])
    @app.post("/ci/claims", tags=["workspaces"])
    @app.post("/ci/workspace/claim", tags=["workspaces"])
    @app.post("/ci/workspaces/claim", tags=["workspaces"])
    @app.post("/workspace", tags=["workspaces"])
    @app.post("/workspaces", tags=["workspaces"])
    @app.post("/workspace/claim", tags=["workspaces"])
    @app.post("/workspaces/claim", tags=["workspaces"])
    def claim_workspace(
        body: ClaimRequest, wait: bool | None = Query(default=None)
    ) -> JSONResponse:
        """Claim one of the two test worktrees.

        Body: ``{"request_id", "test_id", "candidate_sha", "wait"?}``.
        Success returns ``claim_id`` + absolute workspace ``path`` whose HEAD
        is exactly ``candidate_sha``. Same ``request_id`` is allocated once.
        """
        return _do_claim(body, wait)

    @app.post("/ci/tasks/{test_id}/claim", tags=["workspaces"])
    @app.post("/tasks/{test_id}/claim", tags=["workspaces"])
    def claim_task_workspace(
        test_id: str,
        body: TaskClaimRequest,
        wait: bool | None = Query(default=None),
    ) -> JSONResponse:
        """Nested variant: test_id comes from the /ci/tasks path segment."""
        effective_test_id = test_id or body.test_id
        claim_body = ClaimRequest(
            request_id=body.request_id,
            test_id=effective_test_id,
            candidate_sha=body.candidate_sha,
            wait=body.wait,
        )
        return _do_claim(claim_body, wait if wait is not None else body.wait)

    def _do_return(claim_id: str | None, body: ReturnRequest | None) -> dict[str, Any]:
        cid = claim_id or (body.claim_id if body is not None else None)
        if not cid:
            raise ClaimIdRequiredError(
                "claim_id is required (path segment or request body)"
            )
        cid = cid.strip()
        before = ws.get_record(cid)
        was_terminal = before.status.value == "returned"
        rec = ws.return_claim(cid)
        payload = ws.payload(rec, replay=was_terminal)
        payload["returned"] = True
        if was_terminal:
            payload["duplicate_return"] = True
        return payload

    @app.post("/return", tags=["workspaces"])
    @app.post("/returns", tags=["workspaces"])
    @app.post("/ci/return", tags=["workspaces"])
    @app.post("/ci/returns", tags=["workspaces"])
    @app.post("/claims/return", tags=["workspaces"])
    @app.post("/workspace/return", tags=["workspaces"])
    @app.post("/workspaces/return", tags=["workspaces"])
    def return_workspace(body: ReturnRequest | None = None) -> dict[str, Any]:
        """Return a workspace using its claim_id; failed cleanup is retryable."""
        return _do_return(None, body)

    @app.post("/claim/{claim_id}/return", tags=["workspaces"])
    @app.post("/claims/{claim_id}/return", tags=["workspaces"])
    @app.post("/workspace/{claim_id}/return", tags=["workspaces"])
    @app.post("/workspaces/{claim_id}/return", tags=["workspaces"])
    def return_workspace_by_path(
        claim_id: str, body: ReturnRequest | None = None
    ) -> dict[str, Any]:
        return _do_return(claim_id, body)

    @app.delete("/claim/{claim_id}", tags=["workspaces"])
    @app.delete("/claims/{claim_id}", tags=["workspaces"])
    @app.delete("/workspace/{claim_id}", tags=["workspaces"])
    @app.delete("/workspaces/{claim_id}", tags=["workspaces"])
    def delete_workspace_claim(
        claim_id: str, body: ReturnRequest | None = None
    ) -> dict[str, Any]:
        return _do_return(claim_id, body)

    @app.get("/workspaces", tags=["workspaces"])
    @app.get("/workspace", tags=["workspaces"])
    @app.get("/claims", tags=["workspaces"])
    @app.get("/ci/claims", tags=["workspaces"])
    @app.get("/ci/workspaces", tags=["workspaces"])
    @app.get("/slots", tags=["workspaces"])
    def list_workspaces() -> dict[str, Any]:
        """Pool occupancy: preparing/cleaning slots count as occupied."""
        return ws.snapshot()

    @app.get("/workspaces/{claim_id}", tags=["workspaces"])
    @app.get("/workspace/{claim_id}", tags=["workspaces"])
    @app.get("/claims/{claim_id}", tags=["workspaces"])
    @app.get("/claim/{claim_id}", tags=["workspaces"])
    def get_workspace(claim_id: str) -> dict[str, Any]:
        return ws.payload(ws.get_record(claim_id))

    @app.get("/workspaces/{claim_id}/head", tags=["workspaces"])
    @app.get("/claims/{claim_id}/head", tags=["workspaces"])
    @app.get("/ci/claims/{claim_id}/head", tags=["workspaces"])
    def workspace_head(claim_id: str) -> dict[str, Any]:
        """Actually run git in the directory and compare HEAD to the candidate."""
        return ws.head_info(claim_id)

    return app


# Default ASGI application used by `uvicorn app.main:app`.
app = create_app()
