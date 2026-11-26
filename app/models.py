"""Pydantic state/API models for the merge queue."""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class CandidateState(str, Enum):
    #: Merge commit built, waiting for a CI report.
    TESTING = "testing"
    #: CI reported success (possibly not adopted yet).
    SUCCESS = "success"
    #: CI reported failure (possibly not adopted yet by a follower).
    FAILURE = "failure"
    #: Baseline moved / head rejected / rebuilt — reports must be ignored.
    INVALIDATED = "invalidated"


class EntryStatus(str, Enum):
    #: Accepted but no candidate currently exists (transient / being rebuilt).
    QUEUED = "queued"
    #: Has a live candidate waiting for CI.
    TESTING = "testing"
    #: Follower got a green report; waiting for head to land.
    PASSED_WAITING = "passed_waiting"
    #: Follower got a red report; waiting for head outcome before adopting it.
    FAILED_WAITING = "failed_waiting"
    #: Follower conflicts with the head candidate; waiting for head result.
    WAITING_HEAD = "waiting_head"
    #: Terminal: landed on main.
    MERGED = "merged"
    #: Terminal: CI failure was adopted and the submission was returned.
    REJECTED_CI = "rejected_ci"
    #: Terminal: merge conflict against the current baseline.
    REJECTED_CONFLICT = "rejected_conflict"


ACTIVE_STATUSES = {
    EntryStatus.QUEUED,
    EntryStatus.TESTING,
    EntryStatus.PASSED_WAITING,
    EntryStatus.FAILED_WAITING,
    EntryStatus.WAITING_HEAD,
}


class ReportInfo(BaseModel):
    result: Literal["success", "failure"]
    note: str | None = None
    reported_at: float


class Candidate(BaseModel):
    #: Human/CI facing attempt number, e.g. ``T0001``. Changes on every rebuild.
    test_id: str
    #: 1 = based directly on main, 2 = stacked on the head candidate.
    position: int
    #: Original commit SHA supplied through /enqueue.
    submitted_sha: str
    #: Baseline of this merge commit (main tip for position 1, head candidate for 2).
    base_sha: str
    #: The real merge commit created with commit-tree.
    candidate_sha: str
    state: CandidateState = CandidateState.TESTING
    created_at: float
    updated_at: float
    report: ReportInfo | None = None
    invalid_reason: str | None = None


class Entry(BaseModel):
    seq: int
    entry_id: str
    submitted_sha: str
    short_sha: str
    subject: str = ""
    status: EntryStatus = EntryStatus.QUEUED
    reason: str | None = None
    conflict_files: list[str] = Field(default_factory=list)
    #: Points at the single non-invalidated candidate, if any.
    current_test_id: str | None = None
    landed_sha: str | None = None
    enqueued_at: float
    updated_at: float
    finished_at: float | None = None
    candidates: list[Candidate] = Field(default_factory=list)

    def current_candidate(self) -> Candidate | None:
        if self.current_test_id is None:
            return None
        for cand in reversed(self.candidates):
            if cand.test_id == self.current_test_id:
                return cand
        return None


class QueueState(BaseModel):
    schema_version: int = 1
    test_seq: int = 0
    entry_seq: int = 0
    #: Main tip the active candidates are currently based on / aligned with.
    known_main_sha: str | None = None
    entries: list[Entry] = Field(default_factory=list)
    history: list[Entry] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# API payloads
# --------------------------------------------------------------------------- #


class EnqueueRequest(BaseModel):
    sha: str = Field(min_length=1, description="Any valid commit SHA/ref to land.")


class ReportRequest(BaseModel):
    test_id: str = Field(min_length=1)
    candidate_sha: str = Field(min_length=1)
    result: Literal["success", "failure"]
    note: str | None = None


# --------------------------------------------------------------------------- #
# Workspace claim / return
# --------------------------------------------------------------------------- #


class ClaimStatus(str, Enum):
    #: Slot reserved; background checkout is in progress (occupies a slot).
    PREPARING = "preparing"
    #: Checkout finished and pair still current; directory delivered.
    DELIVERED = "delivered"
    #: Return accepted; worktree/directory cleanup in progress (still occupies).
    CLEANING = "cleaning"
    #: Cleanup finished after a return; slot freed (idempotent terminal).
    RETURNED = "returned"
    #: Cleanup raised; slot stays occupied and the return can be retried.
    CLEANUP_FAILED = "cleanup_failed"
    #: Preparation failed (checkout error / stale pair) and cleanup finished;
    #: nothing was delivered and the slot is free. Terminal.
    FAILED = "failed"


class ClaimRequest(BaseModel):
    """Executor asks for a test workspace.

    Field aliases cover the common naming variants (request number may be
    spelled ``request_id`` / ``req_id`` / ``request_no``).
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    request_id: str = Field(
        min_length=1,
        validation_alias=AliasChoices(
            "request_id",
            "req_id",
            "request_no",
            "req_no",
            "request_number",
            "requestId",
            "requestNo",
            "request",
            "no",
        ),
    )
    test_id: str = Field(
        min_length=1,
        validation_alias=AliasChoices(
            "test_id", "testId", "test_no", "testNo"
        ),
    )
    candidate_sha: str = Field(
        min_length=1,
        validation_alias=AliasChoices(
            "candidate_sha", "sha", "candidate", "candidateSha"
        ),
    )
    wait: bool = Field(
        default=True,
        description="When false, return 202 + the preparing claim immediately.",
    )


class TaskClaimRequest(BaseModel):
    """Claim body for the nested ``/ci/tasks/{test_id}/claim`` route."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    request_id: str = Field(
        min_length=1,
        validation_alias=AliasChoices(
            "request_id",
            "req_id",
            "request_no",
            "req_no",
            "request_number",
            "requestId",
            "requestNo",
            "request",
            "no",
        ),
    )
    candidate_sha: str = Field(
        min_length=1,
        validation_alias=AliasChoices(
            "candidate_sha", "sha", "candidate", "candidateSha"
        ),
    )
    wait: bool = True
    test_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "test_id", "testId", "test_no", "testNo"
        ),
    )


class ReturnRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    claim_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "claim_id",
            "id",
            "claim",
            "claim_no",
            "claim_number",
            "claimId",
        ),
    )


class ClaimRecord(BaseModel):
    claim_id: str
    request_id: str
    test_id: str
    candidate_sha: str
    status: ClaimStatus = ClaimStatus.PREPARING
    slot: int | None = None
    slot_name: str | None = None
    path: str | None = None
    generation: int = 0
    head_sha: str | None = None
    detached: bool | None = None
    #: True once a usable directory was delivered, even if later invalidated.
    delivered: bool = False
    #: Whether a slot is currently accounted as occupied by this claim.
    occupied: bool = True
    idempotent_replay: bool = False
    error_code: str | None = None
    error_status: int | None = None
    error_message: str | None = None
    cleanup_error: str | None = None
    created_at: float
    updated_at: float
    delivered_at: float | None = None
    finished_at: float | None = None
