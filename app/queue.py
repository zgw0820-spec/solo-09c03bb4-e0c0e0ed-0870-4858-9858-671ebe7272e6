"""The two-slot merge queue state machine.

Invariants enforced here (all mutations happen under one re-entrant lock):

* At most ``settings.max_entries`` active entries (2 by requirement).
* Position 1 candidate is a merge commit based on the current main tip;
  position 2 candidate is stacked on the position 1 candidate.
* Every rebuild mints a fresh ``test_id``; old candidates are marked
  ``invalidated`` and reports against them can never change state.
* Landing uses ``git update-ref main <candidate> <candidate.base_sha>`` so
  main is advanced to the tested candidate iff it still sits on its baseline.
* External movement of main invalidates every live candidate and rebuilds the
  chain against the new baseline.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from .config import Settings
from .gitrepo import GitError, GitRepo, MergeResult
from .models import (
    ACTIVE_STATUSES,
    Candidate,
    CandidateState,
    Entry,
    EntryStatus,
    QueueState,
    ReportInfo,
)

logger = logging.getLogger("merge_queue")


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class QueueError(Exception):
    status_code = 400
    code = "queue_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        self.extra = extra


class NotFoundError(QueueError):
    status_code = 404
    code = "not_found"


class ConflictError(QueueError):
    status_code = 409
    code = "conflict"


class ValidationError(QueueError):
    status_code = 422
    code = "invalid_commit"


class QueueFullError(ConflictError):
    code = "queue_full"


class RepoNotReadyError(QueueError):
    status_code = 409
    code = "repo_not_ready"


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #


class MergeQueue:
    def __init__(self, settings: Settings, repo: GitRepo | None = None) -> None:
        self.settings = settings
        self.git = repo or GitRepo(
            settings.repo_path,
            base_branch=settings.base_branch,
            author_name=settings.git_author_name,
            author_email=settings.git_author_email,
        )
        self.state_path: Path = settings.state_path
        self._lock = threading.RLock()
        self.state = self._load_state_locked()
        # Re-base onto whatever the git ref says right now; if main moved while
        # the process was stopped this rebuilds all candidates.
        self.sync()

    # -- persistence ------------------------------------------------------- #

    def _load_state_locked(self) -> QueueState:
        if self.state_path.exists():
            try:
                data = self.state_path.read_text(encoding="utf-8")
                return QueueState.model_validate_json(data)
            except (json.JSONDecodeError, ValueError) as exc:
                backup = self.state_path.with_suffix(".corrupt.json")
                logger.exception("state file unreadable; backing up to %s", backup)
                try:
                    self.state_path.rename(backup)
                except OSError:
                    pass
        return QueueState()

    def _persist_locked(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name(
            f".{self.state_path.name}.tmp-{threading.get_ident()}"
        )
        tmp.write_text(
            self.state.model_dump_json(indent=2), encoding="utf-8"
        )
        tmp.replace(self.state_path)

    # -- small helpers ----------------------------------------------------- #

    def _now(self) -> float:
        return time.time()

    def _new_test_id_locked(self) -> str:
        self.state.test_seq += 1
        return f"T{self.state.test_seq:04d}"

    def _new_entry_id_locked(self) -> str:
        self.state.entry_seq += 1
        return f"E{self.state.entry_seq:04d}"

    def _require_repo_locked(self) -> str:
        if not self.git.is_git_repo():
            raise RepoNotReadyError(
                f"{self.settings.repo_path} is not a git repository"
            )
        main_sha = self.git.main_sha()
        if not main_sha:
            raise RepoNotReadyError(
                f"branch {self.settings.base_branch!r} has no commit yet"
            )
        return main_sha

    def _find_test_locked(
        self, test_id: str
    ) -> tuple[Entry | None, Candidate | None, bool]:
        """Return (entry, candidate, in_history)."""
        for entry in self.state.entries:
            for cand in entry.candidates:
                if cand.test_id == test_id:
                    return entry, cand, False
        for entry in self.state.history:
            for cand in entry.candidates:
                if cand.test_id == test_id:
                    return entry, cand, True
        return None, None, False

    def _invalidate_candidate_locked(
        self, entry: Entry, cand: Candidate, reason: str
    ) -> None:
        cand.state = CandidateState.INVALIDATED
        cand.invalid_reason = reason
        cand.updated_at = self._now()
        if entry.current_test_id == cand.test_id:
            entry.current_test_id = None
        if entry.status in (
            EntryStatus.TESTING,
            EntryStatus.PASSED_WAITING,
            EntryStatus.FAILED_WAITING,
        ):
            entry.status = EntryStatus.QUEUED
        entry.reason = reason
        entry.updated_at = self._now()

    def _invalidate_all_locked(self, reason: str) -> None:
        for entry in self.state.entries:
            cand = entry.current_candidate()
            if cand is not None and cand.state != CandidateState.INVALIDATED:
                self._invalidate_candidate_locked(entry, cand, reason)
            if entry.status == EntryStatus.WAITING_HEAD:
                # A new baseline/head candidate may remove the conflict.
                entry.status = EntryStatus.QUEUED
                entry.reason = f"retry after baseline change: {reason}"
                entry.updated_at = self._now()

    # -- external main tracking ------------------------------------------- #

    def sync(self) -> dict[str, Any]:
        """Detect externally moved main and rebuild; also self-heal state."""
        with self._lock:
            actions: list[str] = []
            changed = self._sync_external_locked(actions)
            changed = self._settle_locked(actions) or changed
            if changed:
                self._persist_locked()
            return {
                "changed": changed,
                "actions": actions,
                "queue": self.snapshot_locked(),
            }

    def _sync_external_locked(self, actions: list[str]) -> bool:
        actual = self.git.main_sha() if self.git.is_git_repo() else None
        if actual is None:
            return False
        if self.state.known_main_sha is None:
            self.state.known_main_sha = actual
            return True
        if actual == self.state.known_main_sha:
            return False

        old = self.state.known_main_sha
        logger.warning(
            "main moved externally %s -> %s; rebuilding candidates",
            (old or "?")[:12],
            actual[:12],
        )
        self._invalidate_all_locked(
            f"main advanced externally {old[:7]} -> {actual[:7]}"
        )
        self.state.known_main_sha = actual
        actions.append("external_main_detected_rebuilt")
        return True

    # -- candidate construction ------------------------------------------- #

    def _build_candidate_locked(
        self, entry: Entry, position: int, base_sha: str, merge: MergeResult
    ) -> Candidate:
        test_id = self._new_test_id_locked()
        message = (
            f"merge-queue: {entry.short_sha} as {test_id} "
            f"(position {position}, base {base_sha[:7]})\n\n"
            f"Submitted-SHA: {entry.submitted_sha}\n"
            f"Queue-Test-ID: {test_id}\n"
        )
        candidate_sha = self.git.commit_merge(
            merge.tree_oid,  # type: ignore[arg-type]
            base_sha,
            entry.submitted_sha,
            message,
        )
        cand = Candidate(
            test_id=test_id,
            position=position,
            submitted_sha=entry.submitted_sha,
            base_sha=base_sha,
            candidate_sha=candidate_sha,
            state=CandidateState.TESTING,
            created_at=self._now(),
            updated_at=self._now(),
        )
        entry.candidates.append(cand)
        entry.current_test_id = test_id
        entry.status = EntryStatus.TESTING
        entry.reason = None
        entry.conflict_files = []
        entry.updated_at = self._now()
        return cand

    def _reconcile_locked(self, actions: list[str]) -> bool:
        """Make sure every entry that can have a candidate has one.

        Returns True when any structural change was made.
        """
        changed = False
        base_sha = self.state.known_main_sha
        if not base_sha:
            return False

        i = 0
        while i < len(self.state.entries):
            entry = self.state.entries[i]
            cand = entry.current_candidate()

            if cand is not None:
                # Chain the next position onto this candidate.
                base_sha = cand.candidate_sha
                i += 1
                continue

            # Follower conflict against the head candidate: do nothing until
            # the head reaches a result (or the baseline changes).
            if entry.status == EntryStatus.WAITING_HEAD and i >= 1:
                head_cand = self.state.entries[0].current_candidate()
                if head_cand is not None:
                    base_sha = head_cand.candidate_sha
                i += 1
                continue

            try:
                merge = self.git.merge_tree(base_sha, entry.submitted_sha)
            except GitError:
                logger.exception("merge-tree failed for %s", entry.entry_id)
                raise

            if merge.conflict:
                if i == 0:
                    # Head conflict -> return the submission immediately.
                    self._finish_conflict_locked(entry, merge)
                    self.state.entries.pop(i)
                    self.state.history.insert(0, entry)
                    self._trim_history_locked()
                    actions.append(f"head_conflict_rejected:{entry.entry_id}")
                    changed = True
                    # Current slot now holds the old follower; base stays main.
                    base_sha = self.state.known_main_sha
                    continue

                # Follower conflict: wait for the head's result.
                entry.status = EntryStatus.WAITING_HEAD
                entry.conflict_files = merge.conflict_files
                entry.reason = (
                    "merge conflict against the head candidate; "
                    "waiting for the head result before rejecting/rebasing"
                )
                entry.updated_at = self._now()
                actions.append(f"follower_conflict_waiting:{entry.entry_id}")
                changed = True
                i += 1
                continue

            position = i + 1
            cand = self._build_candidate_locked(entry, position, base_sha, merge)
            actions.append(f"candidate_built:{entry.entry_id}:{cand.test_id}")
            changed = True
            base_sha = cand.candidate_sha
            i += 1

        return changed

    def _finish_conflict_locked(self, entry: Entry, merge: MergeResult) -> None:
        entry.status = EntryStatus.REJECTED_CONFLICT
        entry.conflict_files = merge.conflict_files
        entry.reason = (
            "merge conflict with the current baseline"
            + (f": {', '.join(merge.conflict_files)}" if merge.conflict_files else "")
        )
        entry.current_test_id = None
        entry.finished_at = self._now()
        entry.updated_at = entry.finished_at

    def _trim_history_locked(self) -> None:
        limit = self.settings.history_limit
        if len(self.state.history) > limit:
            self.state.history = self.state.history[:limit]

    # -- adoption / landing ------------------------------------------------ #

    def _settle_locked(self, actions: list[str]) -> bool:
        """Reconcile candidates and adopt reports of the current head.

        Only entries[0] can be landed/rejected; a reported follower keeps
        waiting until it becomes the head.
        """
        changed = False
        for _ in range(2 * self.settings.max_entries + 4):
            step_changed = False
            if self._reconcile_locked(actions):
                step_changed = True
            if self._advance_head_locked(actions):
                step_changed = True
            if not step_changed:
                break
            changed = True
        return changed

    def _advance_head_locked(self, actions: list[str]) -> bool:
        if not self.state.entries:
            return False
        entry = self.state.entries[0]
        cand = entry.current_candidate()
        if cand is None or cand.state == CandidateState.TESTING:
            return False

        if cand.state == CandidateState.SUCCESS:
            return self._land_success_head_locked(entry, cand, actions)

        if cand.state == CandidateState.FAILURE:
            return self._reject_failed_head_locked(entry, cand, actions)

        return False

    def _land_success_head_locked(
        self, entry: Entry, cand: Candidate, actions: list[str]
    ) -> bool:
        # Defensive baseline alignment check.
        if cand.base_sha != self.state.known_main_sha:
            actual = self.git.main_sha()
            self._invalidate_all_locked(
                "candidate baseline no longer matches known main"
            )
            if actual:
                self.state.known_main_sha = actual
            actions.append(f"baseline_mismatch_rebuilt:{entry.entry_id}")
            return True

        ok = self.git.compare_and_swap_main(cand.candidate_sha, cand.base_sha)
        if not ok:
            # The atomic old-value guard failed: somebody moved main in the
            # meantime. Rebuild the whole chain on the new ref.
            actual = self.git.main_sha()
            logger.warning("CAS landing failed for %s", cand.test_id)
            self._invalidate_all_locked(
                "main moved before the compare-and-swap landing"
            )
            if actual:
                self.state.known_main_sha = actual
            actions.append(f"cas_failed_rebuilt:{entry.entry_id}")
            return True

        self.state.known_main_sha = cand.candidate_sha
        if self.settings.sync_worktree:
            try:
                self.git.reset_worktree_to_head()
            except GitError:  # pragma: no cover - convenience only
                logger.warning("worktree reset after landing failed", exc_info=True)
        entry.status = EntryStatus.MERGED
        entry.landed_sha = cand.candidate_sha
        entry.reason = f"landed tested candidate {cand.test_id}"
        entry.finished_at = self._now()
        entry.updated_at = entry.finished_at
        self.state.entries.pop(0)
        self.state.history.insert(0, entry)
        self._trim_history_locked()
        actions.append(f"merged:{entry.entry_id}:{cand.test_id}:{cand.candidate_sha}")

        # If the next entry already has a green/red report against a candidate
        # based on this exact commit, the next settle iteration adopts it with
        # no retest.
        return True

    def _reject_failed_head_locked(
        self, entry: Entry, cand: Candidate, actions: list[str]
    ) -> bool:
        entry.status = EntryStatus.REJECTED_CI
        entry.reason = (
            f"CI reported failure for {cand.test_id}; submission returned"
        )
        entry.finished_at = self._now()
        entry.updated_at = entry.finished_at
        self.state.entries.pop(0)
        self.state.history.insert(0, entry)
        self._trim_history_locked()
        actions.append(f"ci_rejected:{entry.entry_id}:{cand.test_id}")

        # Every remaining candidate was stacked on the discarded head
        # candidate(s): invalidate and rebuild from the current main.
        reason = f"head {entry.entry_id} was rejected; rebuild from current main"
        for rem in self.state.entries:
            rem_cand = rem.current_candidate()
            if rem_cand is not None:
                self._invalidate_candidate_locked(rem, rem_cand, reason)
            elif rem.status == EntryStatus.WAITING_HEAD:
                rem.status = EntryStatus.QUEUED
                rem.reason = reason
                rem.updated_at = self._now()
        actions.append("remaining_rebuilt_from_main")
        return True

    # -- public operations ------------------------------------------------- #

    def enqueue(self, raw_sha: str) -> dict[str, Any]:
        with self._lock:
            actions: list[str] = []
            self._require_repo_locked()
            self._sync_external_locked(actions)

            full_sha = self.git.resolve_commit(raw_sha.strip())
            if full_sha is None:
                raise ValidationError(f"commit {raw_sha!r} does not exist")

            main_sha = self.state.known_main_sha or self.git.main_sha()
            assert main_sha is not None
            if self.git.is_ancestor(full_sha, main_sha):
                raise ConflictError(
                    f"commit {full_sha[:12]} is already reachable from "
                    f"{self.settings.base_branch}",
                    code="already_merged",
                )

            # Duplicate is reported before capacity so a retry of an existing
            # submission never looks like a full-queue rejection.
            for existing in self.state.entries:
                if existing.submitted_sha == full_sha:
                    raise ConflictError(
                        f"commit {full_sha[:12]} is already queued as "
                        f"{existing.entry_id}",
                        code="duplicate_entry",
                        entry_id=existing.entry_id,
                    )

            if len(self.state.entries) >= self.settings.max_entries:
                raise QueueFullError(
                    f"merge queue already holds {self.settings.max_entries} "
                    "active entries",
                    active=[e.entry_id for e in self.state.entries],
                )

            entry = Entry(
                seq=self.state.entry_seq + 1,
                entry_id=self._new_entry_id_locked(),
                submitted_sha=full_sha,
                short_sha=full_sha[:12],
                subject=self.git.subject(full_sha),
                status=EntryStatus.QUEUED,
                enqueued_at=self._now(),
                updated_at=self._now(),
            )
            self.state.entries.append(entry)
            actions.append(f"enqueued:{entry.entry_id}")

            self._settle_locked(actions)
            self._persist_locked()
            return {
                "entry": entry.model_dump(mode="json"),
                "actions": actions,
                "queue": self.snapshot_locked(),
            }

    def submit_report(
        self,
        test_id: str,
        candidate_sha: str,
        result: str,
        note: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            actions: list[str] = []
            self._require_repo_locked()
            # Any external movement first invalidates stale candidates and the
            # queue is rebuilt on the new baseline before the report is judged.
            moved = self._sync_external_locked(actions)
            settled = self._settle_locked(actions)
            if moved or settled:
                self._persist_locked()

            entry, cand, in_history = self._find_test_locked(test_id)
            if entry is None or cand is None:
                raise NotFoundError(
                    f"unknown test_id {test_id!r}", code="unknown_test_id"
                )

            if cand.candidate_sha != candidate_sha.strip():
                raise ConflictError(
                    "candidate_sha does not match test_id "
                    f"{test_id}; report ignored",
                    code="sha_mismatch",
                    expected_candidate_sha=cand.candidate_sha,
                )

            if cand.state == CandidateState.INVALIDATED:
                raise ConflictError(
                    f"candidate {test_id} is作废/invalidated and reports "
                    "against it no longer take effect",
                    code="stale_candidate",
                    invalid_reason=cand.invalid_reason,
                )

            if cand.state in (CandidateState.SUCCESS, CandidateState.FAILURE):
                duplicate = cand.report is not None and cand.report.result == result
                if duplicate:
                    # Idempotent CI retry: never transition twice.
                    return {
                        "accepted": True,
                        "duplicate": True,
                        "adopted": entry.status
                        not in (
                            EntryStatus.PASSED_WAITING,
                            EntryStatus.FAILED_WAITING,
                        ),
                        "actions": ["duplicate_report_no_transition"],
                        "entry": entry.model_dump(mode="json"),
                        "queue": self.snapshot_locked(),
                    }
                raise ConflictError(
                    f"test {test_id} already reported "
                    f"{cand.state.value}; conflicting report ignored",
                    code="result_already_recorded",
                    recorded=cand.state.value,
                )

            if in_history:
                # A testing candidate should never sit in history; guard anyway.
                raise ConflictError(
                    f"test {test_id} belongs to finished entry "
                    f"{entry.entry_id} ({entry.status.value})",
                    code="entry_finished",
                    entry_status=entry.status.value,
                )

            # Record the fresh report.
            cand.state = (
                CandidateState.SUCCESS
                if result == "success"
                else CandidateState.FAILURE
            )
            cand.report = ReportInfo(
                result=result, note=note, reported_at=self._now()
            )
            cand.updated_at = self._now()

            index = next(
                (
                    i
                    for i, e in enumerate(self.state.entries)
                    if e.entry_id == entry.entry_id
                ),
                None,
            )
            if index == 1:
                # Follower result is recorded but only adopted once head lands
                # or is rejected.
                entry.status = (
                    EntryStatus.PASSED_WAITING
                    if result == "success"
                    else EntryStatus.FAILED_WAITING
                )
                entry.reason = (
                    f"CI {result} for {test_id}; waiting for head outcome "
                    "before adopting this result"
                )
                entry.updated_at = self._now()
                actions.append(f"follower_result_recorded_waiting:{entry.entry_id}")
            else:
                actions.append(f"head_result_recorded:{entry.entry_id}:{result}")

            self._settle_locked(actions)
            self._persist_locked()

            merged_actions = [a for a in actions if a.startswith("merged:")]
            return {
                "accepted": True,
                "duplicate": False,
                "adopted": index == 0 or bool(merged_actions),
                "actions": actions,
                "entry": entry.model_dump(mode="json"),
                "queue": self.snapshot_locked(),
            }

    def get_entry(self, entry_id: str) -> Entry:
        with self._lock:
            for entry in self.state.entries:
                if entry.entry_id == entry_id:
                    return entry
            for entry in self.state.history:
                if entry.entry_id == entry_id:
                    return entry
            raise NotFoundError(f"no entry {entry_id!r}", code="unknown_entry")

    def ci_tasks(self, pending_only: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            actions: list[str] = []
            changed = self._sync_external_locked(actions)
            changed = self._settle_locked(actions) or changed
            if changed:
                self._persist_locked()
            tasks: list[dict[str, Any]] = []
            for pos, entry in enumerate(self.state.entries, start=1):
                cand = entry.current_candidate()
                if cand is None:
                    continue
                if pending_only and cand.state != CandidateState.TESTING:
                    continue
                tasks.append(
                    {
                        "entry_id": entry.entry_id,
                        "position": pos,
                        "test_id": cand.test_id,
                        "candidate_sha": cand.candidate_sha,
                        "base_sha": cand.base_sha,
                        "submitted_sha": entry.submitted_sha,
                        "candidate_state": cand.state.value,
                        "awaiting_report": cand.state == CandidateState.TESTING,
                    }
                )
            return tasks

    def ci_task(self, test_id: str) -> dict[str, Any]:
        with self._lock:
            entry, cand, in_history = self._find_test_locked(test_id)
            if entry is None or cand is None:
                raise NotFoundError(
                    f"unknown test_id {test_id!r}", code="unknown_test_id"
                )
            return {
                "entry_id": entry.entry_id,
                "in_history": in_history,
                "test_id": cand.test_id,
                "candidate_sha": cand.candidate_sha,
                "base_sha": cand.base_sha,
                "state": cand.state.value,
                "submitted_sha": cand.submitted_sha,
            }

    # -- workspace claim pairing ------------------------------------------- #
    # These are read/additive checks used by the workspace pool. They apply the
    # exact same (test_id, candidate_sha) pairing rules as CI reports, but they
    # never record a report or otherwise change the CI state machine.

    def require_claimable_pair(
        self, test_id: str, candidate_sha: str
    ) -> dict[str, Any]:
        """Validate a claim submission before a slot is allocated.

        Raises the same error codes as /ci/report for unknown / mismatched /
        stale pairs. On success returns a small immutable-ish info dict.
        """
        with self._lock:
            actions: list[str] = []
            self._require_repo_locked()
            moved = self._sync_external_locked(actions)
            settled = self._settle_locked(actions)
            if moved or settled:
                self._persist_locked()

            entry, cand, in_history = self._find_test_locked(test_id)
            if entry is None or cand is None:
                raise NotFoundError(
                    f"unknown test_id {test_id!r}", code="unknown_test_id"
                )
            if cand.candidate_sha != candidate_sha.strip():
                raise ConflictError(
                    "candidate_sha does not match test_id "
                    f"{test_id}; claim refused",
                    code="sha_mismatch",
                    expected_candidate_sha=cand.candidate_sha,
                )
            if (
                in_history
                or entry.current_test_id != cand.test_id
                or cand.state == CandidateState.INVALIDATED
            ):
                raise ConflictError(
                    f"candidate {test_id} is no longer a current queue "
                    "candidate; claim refused",
                    code="stale_candidate",
                    invalid_reason=cand.invalid_reason,
                )
            return {
                "entry_id": entry.entry_id,
                "position": next(
                    (
                        i + 1
                        for i, e in enumerate(self.state.entries)
                        if e.entry_id == entry.entry_id
                    ),
                    None,
                ),
                "test_id": cand.test_id,
                "candidate_sha": cand.candidate_sha,
                "base_sha": cand.base_sha,
            }

    def is_pair_current(
        self, test_id: str, candidate_sha: str
    ) -> tuple[bool, str | None]:
        """Re-check a pair after checkout finished.

        Runs the usual lazy external-main sync/settle first, so a main move
        that happened during preparation invalidates the pair exactly as any
        API call would observe. Never raises for state problems.
        """
        with self._lock:
            try:
                if self.git.is_git_repo():
                    actions: list[str] = []
                    changed = self._sync_external_locked(actions)
                    changed = self._settle_locked(actions) or changed
                    if changed:
                        self._persist_locked()
            except Exception:  # pragma: no cover - defensive currency check
                logger.exception("currency recheck sync failed for %s", test_id)

            entry, cand, in_history = self._find_test_locked(test_id)
            if entry is None or cand is None:
                return False, "unknown_test_id"
            if cand.candidate_sha != (candidate_sha or "").strip():
                return False, "sha_mismatch"
            if in_history:
                return False, "entry_finished"
            if (
                entry.current_test_id != cand.test_id
                or cand.state == CandidateState.INVALIDATED
            ):
                return False, "stale_candidate"
            return True, None

    # -- snapshots --------------------------------------------------------- #

    def snapshot_locked(self) -> dict[str, Any]:
        actual_main = self.git.main_sha() if self.git.is_git_repo() else None
        return {
            "base_branch": self.settings.base_branch,
            "main_sha": actual_main,
            "known_main_sha": self.state.known_main_sha,
            "active_count": len(self.state.entries),
            "max_entries": self.settings.max_entries,
            "entries": [e.model_dump(mode="json") for e in self.state.entries],
            "history": [e.model_dump(mode="json") for e in self.state.history[:20]],
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            changed = self._sync_external_locked([])
            changed = self._settle_locked([]) or changed
            if changed:
                self._persist_locked()
            return self.snapshot_locked()
