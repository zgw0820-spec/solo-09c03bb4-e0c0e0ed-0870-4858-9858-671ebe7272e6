"""Thin wrapper around the git plumbing commands used by the queue.

The service never checks out branches and never touches the repository's
worktree or index. Candidate commits are produced with::

    git merge-tree --write-tree <base> <incoming>   # 3-way merge result as a tree
    git commit-tree <tree> -p <base> -p <incoming>  # real two-parent merge commit
    git update-ref refs/heads/main <cand> <base>    # compare-and-swap landing

All invocations use argument lists (no shell) and an explicit cwd.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


class GitError(RuntimeError):
    pass


@dataclass
class MergeResult:
    conflict: bool
    tree_oid: str | None = None
    conflict_files: list[str] = field(default_factory=list)
    detail: str = ""


_STAGE_LINE = re.compile(r"^\d{6}\s+[0-9a-f]{40}\s+[123]\t(.+)$")


class GitRepo:
    def __init__(
        self,
        path: Path | str,
        base_branch: str = "main",
        author_name: str = "Merge Queue",
        author_email: str = "merge-queue@example.invalid",
    ) -> None:
        self.path = Path(path)
        self.base_branch = base_branch
        self._identity_env = {
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
        }

    # -- low level --------------------------------------------------------- #

    def _run(
        self, args: list[str], *, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, **self._identity_env}
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=self.path,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except FileNotFoundError as exc:  # pragma: no cover - environment issue
            raise GitError("git executable not found") from exc
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git {' '.join(args[:2])} timed out") from exc
        if check and proc.returncode != 0:
            raise GitError(
                f"git {' '.join(args)} failed ({proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        return proc

    def is_git_repo(self) -> bool:
        return (
            self.path.exists()
            and self._run(["rev-parse", "--git-dir"], check=False).returncode == 0
        )

    def is_bare(self) -> bool:
        proc = self._run(["rev-parse", "--is-bare-repository"], check=False)
        return proc.stdout.strip() == "true"

    def reset_worktree_to_head(self) -> bool:
        """Sync a dedicated worktree after a plumbing ref update.

        Returns False for bare repositories. Callers must only enable this
        for disposable checkouts because it discards uncommitted changes.
        """
        if self.is_bare():
            return False
        self._run(["reset", "--hard", "--quiet", "HEAD"], check=False)
        return True

    # -- reads ------------------------------------------------------------- #

    def main_sha(self) -> str | None:
        proc = self._run(
            ["rev-parse", "--verify", "-q", f"refs/heads/{self.base_branch}"],
            check=False,
        )
        sha = proc.stdout.strip()
        return sha or None

    def resolve_commit(self, sha: str) -> str | None:
        """Resolve arbitrary user input to a full commit SHA. None if invalid."""
        if not sha or sha.startswith("-"):
            return None
        proc = self._run(
            ["rev-parse", "--verify", f"{sha}^{{commit}}"], check=False
        )
        if proc.returncode != 0:
            return None
        full = proc.stdout.strip()
        return full or None

    def subject(self, sha: str) -> str:
        proc = self._run(["log", "-1", "--format=%s", sha], check=False)
        return proc.stdout.strip() if proc.returncode == 0 else ""

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        proc = self._run(
            ["merge-base", "--is-ancestor", ancestor, descendant], check=False
        )
        return proc.returncode == 0

    # -- merge queue operations ------------------------------------------- #

    def merge_tree(self, base_sha: str, incoming_sha: str) -> MergeResult:
        """Perform a lock-free 3-way merge.

        `git merge-tree --write-tree` exits 0 on a clean merge and 1 when the
        merge has conflicts; the first stdout line is always the resulting
        tree OID. Other non-zero codes are real errors.
        """
        proc = self._run(
            ["merge-tree", "--write-tree", base_sha, incoming_sha], check=False
        )
        stdout = proc.stdout or ""
        first_line = stdout.splitlines()[0].strip() if stdout.splitlines() else ""

        if proc.returncode == 0 and re.fullmatch(r"[0-9a-f]{40,64}", first_line):
            return MergeResult(conflict=False, tree_oid=first_line)

        if proc.returncode == 1:
            files: list[str] = []
            for line in stdout.splitlines()[1:]:
                match = _STAGE_LINE.match(line)
                if match:
                    path = match.group(1)
                    if path not in files:
                        files.append(path)
            return MergeResult(
                conflict=True,
                tree_oid=first_line or None,
                conflict_files=files,
                detail=(stdout + proc.stderr).strip(),
            )

        raise GitError(
            f"merge-tree {base_sha[:7]} {incoming_sha[:7]} failed "
            f"({proc.returncode}): {proc.stderr.strip() or stdout.strip()}"
        )

    def commit_merge(
        self, tree_oid: str, base_sha: str, incoming_sha: str, message: str
    ) -> str:
        proc = self._run(
            [
                "commit-tree",
                tree_oid,
                "-p",
                base_sha,
                "-p",
                incoming_sha,
                "-m",
                message,
            ]
        )
        return proc.stdout.strip()

    def compare_and_swap_main(self, new_sha: str, expected_old_sha: str) -> bool:
        """Advance main to new_sha only if it still points at expected_old_sha."""
        proc = self._run(
            [
                "update-ref",
                f"refs/heads/{self.base_branch}",
                new_sha,
                expected_old_sha,
            ],
            check=False,
        )
        return proc.returncode == 0

    # -- linked worktrees (CI test directories) ---------------------------- #

    def add_worktree_detached(self, path: Path | str, sha: str) -> None:
        """Create an independent linked worktree with a detached HEAD at sha.

        This never switches or resets the main worktree: ``git worktree add``
        only registers a new linked checkout and populates ``path``.
        """
        path = str(path)
        proc = self._run(
            ["worktree", "add", "--detach", "--quiet", path, sha],
            check=False,
        )
        if proc.returncode != 0:
            raise GitError(
                f"git worktree add {path} {sha[:12]} failed "
                f"({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
            )

    def remove_worktree(self, path: Path | str, *, force: bool = True) -> bool:
        """Deregister and remove a linked worktree. Returns success."""
        args = ["worktree", "remove"]
        if force:
            args.append("--force")
        args.append(str(path))
        proc = self._run(args, check=False)
        return proc.returncode == 0

    def prune_worktrees(self) -> None:
        self._run(["worktree", "prune"], check=False)

    def worktree_head(self, path: Path | str) -> str | None:
        """Return HEAD commit of an arbitrary checkout directory."""
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=str(path),
            capture_output=True,
            text=True,
            timeout=30,
        )
        sha = proc.stdout.strip()
        return sha or None

    def worktree_is_detached(self, path: Path | str) -> bool:
        proc = subprocess.run(
            ["git", "symbolic-ref", "--quiet", "HEAD"],
            cwd=str(path),
            capture_output=True,
            text=True,
            timeout=30,
        )
        # symbolic-ref succeeds only when HEAD points at a branch ref.
        return proc.returncode != 0
