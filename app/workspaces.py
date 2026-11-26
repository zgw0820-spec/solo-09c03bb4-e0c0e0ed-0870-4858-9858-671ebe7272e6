"""Run-scoped pool of exactly two CI test workspaces.

The build machine keeps a small fixed number of directories (default 2,
matching the two queue seats). Each successful claim gets:

* a unique ``claim_id`` (领取号, ``C0001`` ...) for **this process run only**;
* one fixed slot directory ``<workspace_dir>/slot-1|2`` implemented as a real
  linked ``git worktree`` with a detached HEAD exactly at the candidate SHA;
* an idempotent ``request_id`` (请求号) mapping: a request number is allocated
  at most once and every retry returns the same claim/outcome.

Occupancy rules (a slot counts against the limit in ALL of these states):

    preparing -> delivered -> cleaning -> returned (slot free)
        |             |
        +-> (prep error / stale pair) -> cleaning -> failed (slot free)
                       cleaning error -> cleanup_failed (slot still occupied,
                                        return by claim_id retries cleanup)

Preparation and cleanup perform git/filesystem I/O on background/caller
threads *without* holding the manager or queue locks, so ``/enqueue`` and
``/ci/report`` never wait for a checkout.

Old claim ids can never damage a workspace allocated later: every slot has a
monotonic generation, a cleanup only runs while the slot still belongs to
that exact claim+generation, and a returned claim is an idempotent no-op.
Claim state is purely in memory ("only manage this run's claims"); starting
the service resets the managed slot directories.
"""

from __future__ import annotations

import logging
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .config import Settings
from .models import ClaimRecord, ClaimStatus
from .queue import ConflictError, NotFoundError, QueueError

logger = logging.getLogger("merge_queue.workspaces")


class WorkspacesFullError(ConflictError):
    code = "workspaces_full"
    status_code = 409


class UnknownClaimError(NotFoundError):
    code = "unknown_claim"


class ClaimIdRequiredError(QueueError):
    status_code = 400
    code = "claim_id_required"


class RequestIdConflictError(ConflictError):
    code = "request_id_conflict"


class ClaimPreparationTimeoutError(QueueError):
    status_code = 503
    code = "claim_preparation_timeout"


@dataclass
class Slot:
    index: int
    name: str
    path: Path
    status: str = "free"  # free | preparing | delivered | cleaning | cleanup_failed
    claim_id: str | None = None
    generation: int = 0

    def occupied(self) -> bool:
        return self.status != "free"

    def snapshot(self) -> dict[str, Any]:
        return {
            "slot": self.index,
            "index": self.index,
            "name": self.name,
            "path": str(self.path),
            "status": self.status,
            "state": self.status,
            "occupied": self.occupied(),
            "claim_id": self.claim_id,
            "generation": self.generation,
            "exists": self.path.exists(),
        }


class WorkspaceManager:
    def __init__(self, settings: Settings, queue: Any) -> None:
        self.settings = settings
        self.queue = queue
        self.git = queue.git
        self.root: Path = settings.resolved_workspace_dir()
        count = max(1, int(settings.workspace_slots))
        self.slots: list[Slot] = [
            Slot(index=i, name=f"slot-{i}", path=self.root / f"slot-{i}")
            for i in range(1, count + 1)
        ]
        self._lock = threading.RLock()
        self._claims: dict[str, ClaimRecord] = {}
        self._request_index: dict[str, str] = {}
        self._prep_events: dict[str, threading.Event] = {}
        self._cleanup_events: dict[str, threading.Event] = {}
        self._seq = 0

        # -- Test/demo injection points ------------------------------------ #
        # Each hook is called with the claim record and may block or raise.
        # ``pre_checkout_hook`` runs before `git worktree add`;
        # ``post_checkout_hook`` runs after HEAD is verified but before the
        # currency recheck; ``cleanup_hook`` runs at the start of removal.
        self.pre_checkout_hook: Callable[[ClaimRecord], None] | None = None
        self.post_checkout_hook: Callable[[ClaimRecord], None] | None = None
        self.cleanup_hook: Callable[[ClaimRecord], None] | None = None

    # -- run lifecycle ----------------------------------------------------- #

    def reset_for_run(self) -> dict[str, Any]:
        """Remove slot directories left by a previous process run.

        Only touches paths of the fixed managed slots inside the configured
        workspace root; never touches the managed git repository worktree.
        """
        with self._lock:
            try:
                self.root.mkdir(parents=True, exist_ok=True)
            except OSError:
                logger.exception("cannot create workspace root %s", self.root)
            for slot in self.slots:
                slot.status = "free"
                slot.claim_id = None
                try:
                    if slot.path.exists() or self._git_worktree_registered(slot):
                        logger.info("resetting stale workspace slot %s", slot.path)
                        self.git.remove_worktree(slot.path)
                        if slot.path.exists():
                            shutil.rmtree(slot.path, ignore_errors=True)
                except Exception:  # pragma: no cover - best effort startup cleanup
                    logger.warning(
                        "stale workspace cleanup failed for %s",
                        slot.path,
                        exc_info=True,
                    )
                    try:
                        if slot.path.exists():
                            shutil.rmtree(slot.path, ignore_errors=True)
                    except Exception:
                        logger.exception("forced removal failed for %s", slot.path)
            try:
                self.git.prune_worktrees()
            except Exception:  # pragma: no cover
                logger.warning("worktree prune failed during reset", exc_info=True)
            return self.snapshot_locked()

    def _git_worktree_registered(self, slot: Slot) -> bool:
        try:
            proc = self.git._run(  # noqa: SLF001 - thin wrapper reuse
                ["worktree", "list", "--porcelain"], check=False
            )
            return str(slot.path) in (proc.stdout or "")
        except Exception:
            return False

    # -- claim ------------------------------------------------------------- #

    def submit_claim(
        self,
        *,
        request_id: str,
        test_id: str,
        candidate_sha: str,
        wait: bool = True,
    ) -> tuple[int, ClaimRecord, bool]:
        """Allocate (or replay) a claim.

        Returns ``(http_status_hint, record, created)``. ``http_status_hint``
        is 202 when the caller asked not to wait and preparation is ongoing,
        otherwise 200. Raises QueueError subclasses for all error outcomes.
        """
        request_id = request_id.strip()
        candidate_sha = candidate_sha.strip()

        with self._lock:
            existing_id = self._request_index.get(request_id)
            created = False
            if existing_id is not None:
                rec = self._claims[existing_id]
                if rec.test_id != test_id or rec.candidate_sha != candidate_sha:
                    raise RequestIdConflictError(
                        f"request_id {request_id!r} was already allocated to "
                        f"{rec.claim_id} for {rec.test_id}/"
                        f"{rec.candidate_sha[:10]}; a request number is only "
                        "allocated once",
                        claim_id=rec.claim_id,
                        status_value=rec.status.value,
                    )
                claim_id = existing_id
            else:
                # Validate the paired task BEFORE consuming a slot so bad
                # requests never reduce CI capacity. This takes the queue lock
                # briefly; no checkout happens here.
                pair = self.queue.require_claimable_pair(test_id, candidate_sha)

                slot = self._find_free_slot_locked()
                if slot is None:
                    raise WorkspacesFullError(
                        f"all {len(self.slots)} CI workspace directories are "
                        "occupied (preparing/delivered/cleaning all count)",
                        capacity=len(self.slots),
                        occupied=self._occupied_count_locked(),
                        slots=[s.snapshot() for s in self.slots],
                        claims=[
                            self.payload_locked(r) for r in self._claims.values()
                        ],
                    )

                self._seq += 1
                claim_id = f"C{self._seq:04d}"
                slot.generation += 1
                slot.claim_id = claim_id
                slot.status = ClaimStatus.PREPARING.value
                now = time.time()
                rec = ClaimRecord(
                    claim_id=claim_id,
                    request_id=request_id,
                    test_id=test_id,
                    candidate_sha=candidate_sha,
                    status=ClaimStatus.PREPARING,
                    slot=slot.index,
                    slot_name=slot.name,
                    path=str(slot.path),
                    generation=slot.generation,
                    occupied=True,
                    created_at=now,
                    updated_at=now,
                )
                self._claims[claim_id] = rec
                self._request_index[request_id] = claim_id
                self._prep_events[claim_id] = threading.Event()
                self._cleanup_events[claim_id] = threading.Event()
                created = True

        if created:
            thread = threading.Thread(
                target=self._prepare_safely,
                args=(claim_id,),
                name=f"mq-ws-prep-{claim_id}",
                daemon=True,
            )
            thread.start()

        if not wait:
            with self._lock:
                rec = self._claims[claim_id]
                # 202 only while still preparing; replays of a settled claim
                # are ordinary 200 responses carrying the current record.
                hint = 202 if rec.status == ClaimStatus.PREPARING else 200
            return hint, rec, created

        event = self._prep_events[claim_id]
        if event is not None:
            event.wait(self.settings.claim_wait_timeout)

        with self._lock:
            rec = self._claims[claim_id]
            if rec.status == ClaimStatus.PREPARING:
                raise ClaimPreparationTimeoutError(
                    "workspace preparation did not finish within "
                    f"{self.settings.claim_wait_timeout:.0f}s; poll "
                    f"/claims/{claim_id} or retry with the same request_id",
                    claim_id=claim_id,
                )
            if rec.status == ClaimStatus.CLEANING:
                # Failure path is finalizing its cleanup; wait briefly for the
                # cleanup event so the caller gets the terminal outcome and
                # the slot accounting is settled.
                cev = self._cleanup_events.get(claim_id)

        if rec.status == ClaimStatus.CLEANING and cev is not None:
            cev.wait(self.settings.claim_wait_timeout)

        with self._lock:
            rec = self._claims[claim_id]
            if rec.status in (ClaimStatus.FAILED, ClaimStatus.CLEANUP_FAILED) and (
                rec.error_code is not None
            ):
                raise self._stored_prep_error(rec)
            return 200, rec, created

    @staticmethod
    def _stored_prep_error(rec: ClaimRecord) -> QueueError:
        status = rec.error_status or 500
        message = rec.error_message or f"workspace claim failed ({rec.error_code})"
        extra: dict[str, Any] = dict(
            claim_id=rec.claim_id,
            request_id=rec.request_id,
            workspace_status=rec.status.value,
            cleanup_error=rec.cleanup_error,
            path=rec.path,
        )
        if status == 404:
            return NotFoundError(message, code=rec.error_code, **extra)
        if status == 409:
            return ConflictError(
                message, code=rec.error_code or "claim_conflict", **extra
            )
        return QueueError(
            message,
            code=rec.error_code or "claim_failed",
            status_code=status,
            **extra,
        )

    def _find_free_slot_locked(self) -> Slot | None:
        for slot in self.slots:
            if not slot.occupied():
                return slot
        return None

    def _occupied_count_locked(self) -> int:
        return sum(1 for s in self.slots if s.occupied())

    # -- preparation ------------------------------------------------------- #

    def _prepare_safely(self, claim_id: str) -> None:
        try:
            self._prepare(claim_id)
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("unexpected preparation failure for %s", claim_id)
            self._set_prep_error_locked(
                claim_id,
                "checkout_failed",
                500,
                f"unexpected preparation error: {exc}",
            )
            self._cleanup_after_failure(claim_id)
        finally:
            ev = self._prep_events.get(claim_id)
            if ev is not None:
                ev.set()

    def _prepare(self, claim_id: str) -> None:
        with self._lock:
            rec = self._claims[claim_id]
            slot = self.slots[rec.slot - 1]  # type: ignore[operator]

        # Injection point + optional demo delay, deliberately OUTSIDE all
        # locks so queue APIs stay responsive while a checkout "is running".
        if self.pre_checkout_hook is not None:
            self.pre_checkout_hook(rec)
        delay = float(self.settings.workspace_prep_delay or 0.0)
        if delay > 0:
            time.sleep(delay)

        path = Path(rec.path)  # type: ignore[arg-type]

        # Defensive: a managed slot path should be absent before `worktree add`.
        if path.exists():
            logger.warning("pre-existing slot path %s; clearing before claim", path)
            self.git.remove_worktree(path)
            if path.exists():
                shutil.rmtree(path)

        try:
            self.git.add_worktree_detached(path, rec.candidate_sha)
        except Exception as exc:
            self._set_prep_error_locked(
                claim_id, "checkout_failed", 500, str(exc) or "git worktree add failed"
            )
            self._cleanup_after_failure(claim_id)
            return

        head_sha = self.git.worktree_head(path)
        if head_sha != rec.candidate_sha:
            self._set_prep_error_locked(
                claim_id,
                "checkout_failed",
                500,
                "checked out HEAD "
                f"{(head_sha or '<none>')[:12]} != requested candidate "
                f"{rec.candidate_sha[:12]}",
            )
            self._cleanup_after_failure(claim_id)
            return

        detached = self.git.worktree_is_detached(path)

        if self.post_checkout_hook is not None:
            self.post_checkout_hook(rec)

        # The decisive end-of-preparation check: the pair must still be the
        # entry's current, non-invalidated queue candidate.
        current, reason = self.queue.is_pair_current(
            rec.test_id, rec.candidate_sha
        )
        if not current:
            self._set_prep_error_locked(
                claim_id,
                reason or "stale_candidate",
                409 if reason in ("stale_candidate", "sha_mismatch") else 409,
                "candidate is no longer the current queue candidate after "
                f"checkout ({reason}); workspace will not be delivered",
            )
            self._cleanup_after_failure(claim_id)
            return

        now = time.time()
        with self._lock:
            rec = self._claims[claim_id]
            rec.status = ClaimStatus.DELIVERED
            rec.delivered = True
            rec.occupied = True
            rec.head_sha = head_sha
            rec.detached = detached
            rec.delivered_at = now
            rec.updated_at = now
            slot = self.slots[rec.slot - 1]  # type: ignore[operator]
            # Guard against an impossible-but-defensive ownership change.
            if slot.claim_id == claim_id:
                slot.status = ClaimStatus.DELIVERED.value
        logger.info(
            "delivered %s at %s (HEAD %s)", claim_id, path, rec.candidate_sha[:10]
        )

    def _set_prep_error_locked(
        self, claim_id: str, code: str, status: int, message: str
    ) -> None:
        with self._lock:
            rec = self._claims[claim_id]
            rec.error_code = code
            rec.error_status = status
            rec.error_message = message
            rec.updated_at = time.time()

    def _cleanup_after_failure(self, claim_id: str) -> None:
        """Preparation failed/rejected: clean the slot; free only on success."""
        with self._lock:
            rec = self._claims[claim_id]
            slot = self.slots[rec.slot - 1]  # type: ignore[operator]
            if not self._owns_slot_locked(rec, slot):
                logger.error(
                    "refusing failure cleanup for %s: slot ownership changed",
                    claim_id,
                )
                return
            rec.status = ClaimStatus.CLEANING
            slot.status = ClaimStatus.CLEANING.value
        self._run_cleanup_and_finalize(claim_id, free_on_success=True)

    # -- return / cleanup -------------------------------------------------- #

    def return_claim(self, claim_id: str) -> ClaimRecord:
        """Return a delivered (or failed/cleanup-failed) claim by claim id."""
        with self._lock:
            rec = self._claims.get(claim_id)
            if rec is None:
                raise UnknownClaimError(
                    f"no claim {claim_id!r} in this run; claim state is "
                    "not persisted across restarts",
                )
            status = rec.status

        # If the caller won the race with an in-flight preparation, wait for
        # preparation to settle, then continue with its result.
        if status == ClaimStatus.PREPARING:
            ev = self._prep_events.get(claim_id)
            if ev is not None:
                ev.wait(self.settings.claim_wait_timeout)
            with self._lock:
                rec = self._claims[claim_id]
                status = rec.status

        if status == ClaimStatus.RETURNED:
            # Idempotent replay of an old claim number: MUST be a no-op and
            # can never touch a slot now allocated to a newer claim.
            return rec

        if status == ClaimStatus.CLEANING:
            cev = self._cleanup_events.get(claim_id)
            if cev is not None:
                cev.wait(self.settings.claim_wait_timeout)
            with self._lock:
                return self._claims[claim_id]

        if status == ClaimStatus.FAILED:
            # Prep failed and its cleanup already completed; slot is free.
            return rec

        # DELIVERED or CLEANUP_FAILED -> (retry) cleanup.
        with self._lock:
            rec = self._claims[claim_id]
            slot = self.slots[rec.slot - 1]  # type: ignore[operator]
            if not self._owns_slot_locked(rec, slot):
                # The slot has moved on; never touch the newer workspace.
                raise ConflictError(
                    f"claim {claim_id} no longer owns its slot "
                    f"(current owner {slot.claim_id}); refusing cleanup",
                    code="claim_slot_generation_mismatch",
                    current_claim_id=slot.claim_id,
                )
            rec.status = ClaimStatus.CLEANING
            rec.cleanup_error = None
            slot.status = ClaimStatus.CLEANING.value
            cev = self._cleanup_events.get(claim_id)
            if cev is None:
                cev = threading.Event()
                self._cleanup_events[claim_id] = cev
            cev.clear()

        self._run_cleanup_and_finalize(claim_id, free_on_success=True)

        with self._lock:
            rec = self._claims[claim_id]
            if rec.status == ClaimStatus.CLEANUP_FAILED:
                raise QueueError(
                    f"workspace cleanup failed for {claim_id}; the slot stays "
                    "occupied and the return can be retried with the same "
                    f"claim id: {rec.cleanup_error}",
                    code="cleanup_failed",
                    status_code=500,
                    claim_id=claim_id,
                    path=rec.path,
                    cleanup_error=rec.cleanup_error,
                )
            return rec

    def _owns_slot_locked(self, rec: ClaimRecord, slot: Slot) -> bool:
        return (
            slot.claim_id == rec.claim_id
            and slot.generation == rec.generation
        )

    def _run_cleanup_and_finalize(
        self, claim_id: str, *, free_on_success: bool
    ) -> None:
        with self._lock:
            rec = self._claims[claim_id]
            slot = self.slots[rec.slot - 1]  # type: ignore[operator]
            path = Path(rec.path)  # type: ignore[arg-type]
            # Defense in depth: an old claim generation must never remove a
            # directory that has since been allocated to a newer claim.
            owner_ok = self._owns_slot_locked(rec, slot)

        if not owner_ok:
            logger.error(
                "cleanup for %s skipped: slot %s is now owned by %s "
                "(claim generation %s vs slot generation %s)",
                claim_id,
                slot.name,
                slot.claim_id,
                rec.generation,
                slot.generation,
            )
            cev = self._cleanup_events.get(claim_id)
            if cev is not None:
                cev.set()
            return

        err: str | None = None
        try:
            if self.cleanup_hook is not None:
                self.cleanup_hook(rec)
            # Safety: only ever remove the exact fixed slot directory.
            if path.parent != self.root or not path.name.startswith("slot-"):
                raise RuntimeError(f"refusing to clean unexpected path {path}")
            self.git.remove_worktree(path)
            try:
                self.git.prune_worktrees()
            except Exception:
                pass
            if path.exists():
                shutil.rmtree(path)
            self.git.prune_worktrees()
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            logger.warning("cleanup failed for %s: %s", claim_id, err)

        now = time.time()
        with self._lock:
            rec = self._claims[claim_id]
            slot = self.slots[rec.slot - 1]  # type: ignore[operator]
            if err is not None:
                rec.status = ClaimStatus.CLEANUP_FAILED
                rec.cleanup_error = err
                rec.updated_at = now
                if self._owns_slot_locked(rec, slot):
                    slot.status = ClaimStatus.CLEANUP_FAILED.value
            else:
                rec.cleanup_error = None
                rec.finished_at = now
                rec.updated_at = now
                # If this claim had a preparation error, keep the FAILED
                # terminal status (error_code stays available for replay).
                if rec.error_code is not None and not rec.delivered:
                    rec.status = ClaimStatus.FAILED
                else:
                    rec.status = ClaimStatus.RETURNED
                rec.occupied = False
                if free_on_success and self._owns_slot_locked(rec, slot):
                    slot.status = "free"
                    slot.claim_id = None
                    # generation is intentionally left monotonic; the next
                    # allocation bumps it, invalidating any stale claim.
            cev = self._cleanup_events.get(claim_id)
            if cev is not None:
                cev.set()

    # -- reads ------------------------------------------------------------- #

    def get_record(self, claim_id: str) -> ClaimRecord:
        with self._lock:
            rec = self._claims.get(claim_id)
            if rec is None:
                raise UnknownClaimError(f"no claim {claim_id!r} in this run")
            return rec

    def head_info(self, claim_id: str) -> dict[str, Any]:
        rec = self.get_record(claim_id)
        path = Path(rec.path)  # type: ignore[arg-type]
        if not path.exists():
            raise QueueError(
                f"workspace path for {claim_id} no longer exists",
                code="workspace_path_missing",
                status_code=409,
                claim_id=claim_id,
                path=str(path),
                status_value=rec.status.value,
            )
        head = self.git.worktree_head(path)
        return {
            "claim_id": claim_id,
            "path": str(path),
            "head_sha": head,
            "expected_candidate_sha": rec.candidate_sha,
            "matches": head == rec.candidate_sha,
            "detached": self.git.worktree_is_detached(path),
        }

    def payload(
        self, rec: ClaimRecord, *, replay: bool | None = None, **extra: Any
    ) -> dict[str, Any]:
        with self._lock:
            return self.payload_locked(rec, replay=replay, **extra)

    def payload_locked(
        self, rec: ClaimRecord, *, replay: bool | None = None, **extra: Any
    ) -> dict[str, Any]:
        d = rec.model_dump(mode="json")
        path = rec.path
        d.update(
            {
                # Identity aliases (different clients/tests spell these
                # differently).
                "id": rec.claim_id,
                "claim_no": rec.claim_id,
                "claimId": rec.claim_id,
                "requestId": rec.request_id,
                "testId": rec.test_id,
                "candidateSha": rec.candidate_sha,
                "headSha": rec.head_sha,
                "workspacePath": path,
                "state": rec.status.value,
                # Path aliases: the deliverable is the directory path.
                "path": path,
                "workspace": path,
                "workspace_path": path,
                "workspace_dir": path,
                "workdir": path,
                "working_directory": path,
                "directory": path,
                "dir": path,
                # Structured view for clients that prefer a nested resource.
                "workspace_info": {
                    "claim_id": rec.claim_id,
                    "path": path,
                    "head_sha": rec.head_sha,
                    "status": rec.status.value,
                },
                "duplicate": bool(replay) if replay is not None else rec.idempotent_replay,
                "idempotent": bool(replay) if replay is not None else rec.idempotent_replay,
            }
        )
        if replay is not None:
            d["idempotent_replay"] = replay
        d.update(extra)
        return d

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self.snapshot_locked()

    def snapshot_locked(self) -> dict[str, Any]:
        slots = [s.snapshot() for s in self.slots]
        claims = [self.payload_locked(r) for r in self._claims.values()]
        occupied = sum(1 for s in self.slots if s.occupied())
        counts: dict[str, int] = {}
        for s in self.slots:
            counts[s.status] = counts.get(s.status, 0) + 1
        return {
            "workspace_root": str(self.root),
            "capacity": len(self.slots),
            "slots_total": len(self.slots),
            "max_workspaces": len(self.slots),
            "occupied": occupied,
            "occupied_count": occupied,
            "free": len(self.slots) - occupied,
            "free_slots": len(self.slots) - occupied,
            "count": len(claims),
            "status_counts": counts,
            "slots": slots,
            "workspaces": slots,
            "claims": claims,
        }


# Naming aliases for callers/tests that refer to the pool with another common
# term. They all share the exact same implementation/state semantics.
WorkspacePool = WorkspaceManager
ClaimManager = WorkspaceManager
ClaimPool = WorkspaceManager
