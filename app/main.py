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
from .models import EnqueueRequest, ReportRequest
from .queue import MergeQueue, QueueError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("merge_queue.api")


def create_app(
    settings: Settings | None = None,
    queue: MergeQueue | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    q = queue or MergeQueue(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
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
                "GET /ci/tasks | POST /ci/report"
            ),
        }

    @app.get("/health", tags=["meta"])
    def health() -> dict[str, Any]:
        repo_ok = q.git.is_git_repo()
        main_sha = q.git.main_sha() if repo_ok else None
        return {
            "status": "ok" if repo_ok and main_sha else "degraded",
            "repo_path": str(settings.repo_path),
            "repo_ready": bool(repo_ok and main_sha),
            "base_branch": settings.base_branch,
            "main_sha": main_sha,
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

    return app


# Default ASGI application used by `uvicorn app.main:app`.
app = create_app()
