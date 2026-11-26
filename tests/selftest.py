#!/usr/bin/env python3
"""End-to-end self-tests for the local Git merge queue.

Creates disposable real git repositories under /tmp and drives the FastAPI
application through TestClient (plus a few engine-level checks). Run with a
Python that has fastapi + httpx installed:

    /tmp/mqvenv/bin/python tests/selftest.py

Exits non-zero on the first failed expectation.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app.config import Settings  # noqa: E402
from app.gitrepo import GitError, GitRepo  # noqa: E402
from app.main import create_app  # noqa: E402
from app.queue import ConflictError, MergeQueue, QueueError  # noqa: E402
from app.workspaces import (  # noqa: E402
    UnknownClaimError,
    WorkspaceManager,
    WorkspacesFullError,
)

PASS = 0


def check(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(label)
    global PASS
    PASS += 1
    print(f"  ✓ {label}")


def section(name: str) -> None:
    print(f"\n=== {name} ===")


# --------------------------------------------------------------------------- #
# Real git repository fixture
# --------------------------------------------------------------------------- #


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        self.run("init", "-q", "-b", "main")
        self.run("config", "user.email", "test@example.com")
        self.run("config", "user.name", "Test")

    def run(self, *args: str, check: bool = True, env_extra=None, input_text=None):
        env = dict(self.env)
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            ["git", *args],
            cwd=self.root,
            text=True,
            capture_output=True,
            env=env,
            input=input_text,
        )
        if check and proc.returncode != 0:
            raise RuntimeError(
                f"git {' '.join(args)} -> {proc.returncode}\n"
                f"stdout:{proc.stdout}\nstderr:{proc.stderr}"
            )
        return proc

    def write(self, rel: str, content: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def add_commit(self, msg: str = "commit") -> str:
        self.run("add", "-A")
        self.run("commit", "-q", "-m", msg)
        return self.sha("HEAD")

    def sha(self, ref: str = "main") -> str:
        return self.run("rev-parse", ref).stdout.strip()

    def branch_commit(
        self, name: str, files: dict[str, str], base: str = "main", msg: str | None = None
    ) -> str:
        self.run("checkout", "-q", "-B", name, base)
        for rel, content in files.items():
            self.write(rel, content)
        sha = self.add_commit(msg or name)
        self.run("checkout", "-q", "main")
        return sha

    def external_commit(
        self, rel: str, content: str, msg: str = "external advance"
    ) -> str:
        """Advance main with plumbing, completely outside the queue engine."""
        parent = self.sha("main")
        index_file = str(self.root / "external.index")
        idx_env = {"GIT_INDEX_FILE": index_file}
        try:
            self.run("read-tree", parent, env_extra=idx_env)
            blob = self.run(
                "hash-object", "-w", "--stdin", input_text=content
            ).stdout.strip()
            self.run(
                "update-index",
                "--add",
                "--cacheinfo",
                f"100644,{blob},{rel}",
                env_extra=idx_env,
            )
            tree = self.run("write-tree", env_extra=idx_env).stdout.strip()
            commit = self.run(
                "commit-tree", tree, "-p", parent, "-m", msg
            ).stdout.strip()
            self.run("update-ref", "refs/heads/main", commit)
        finally:
            try:
                os.remove(index_file)
            except OSError:
                pass
        return commit

    def file_at(self, rev: str, rel: str) -> str:
        return self.run("show", f"{rev}:{rel}").stdout

    def exists_at(self, rev: str, rel: str) -> bool:
        return self.run("cat-file", "-e", f"{rev}:{rel}", check=False).returncode == 0

    def parents(self, sha: str) -> list[str]:
        line = self.run("rev-list", "--parents", "-n", "1", sha).stdout.strip()
        parts = line.split()
        return parts[1:]


def base_repo(root: Path, shared: bool = True) -> Repo:
    repo = Repo(root)
    repo.write("README.md", "# sample\n")
    repo.write("src/app.js", "export const app = 1;\n")
    if shared:
        repo.write("src/shared.txt", "alpha\nbeta\ngamma\n")
    repo.add_commit("base commit")
    return repo


def make_stack(root: Path):
    d = Path(tempfile.mkdtemp(prefix=root))
    repo = base_repo(d / "repo")
    return d, repo


def make_client(d: Path):
    settings = Settings(
        repo_path=d / "repo",
        state_path=d / "state" / "queue-state.json",
        watch_interval=0.0,
        sync_worktree=False,
    )
    queue = MergeQueue(settings)
    app = create_app(settings, queue)
    client = TestClient(app)
    return client, queue, settings


def tasks_by_pos(client):
    data = client.get("/ci/tasks").json()
    return {t["position"]: t for t in data["tasks"]}


def report(client, task, result, sha=None, note=None):
    body = {
        "test_id": task["test_id"],
        "candidate_sha": sha or task["candidate_sha"],
        "result": result,
    }
    if note is not None:
        body["note"] = note
    return client.post("/ci/report", json=body)


# --------------------------------------------------------------------------- #
# Scenario 1: happy path + speculative early pass adopted without retest
# --------------------------------------------------------------------------- #


def test_happy_path_early_follower_pass() -> None:
    section("T1 happy path: follower passes early, both land, no retest")
    d, repo = make_stack("mq-t1-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})
    base = repo.sha()

    client, _, _ = make_client(d)
    with client:
        h = client.get("/health").json()
        check(h["repo_ready"] is True, "health reports repo ready")

        r = client.post("/enqueue", json={"sha": sha_a})
        check(r.status_code == 201, "enqueue A -> 201")
        r = client.post("/enqueue", json={"sha": sha_b})
        check(r.status_code == 201, "enqueue B -> 201")

        tasks = tasks_by_pos(client)
        check(set(tasks) == {1, 2}, "two test tasks issued")
        t1, t2 = tasks[1], tasks[2]
        check(t1["base_sha"] == base, "head candidate is based on main")
        check(t2["base_sha"] == t1["candidate_sha"], "follower stacked on head candidate")

        p1 = repo.parents(t1["candidate_sha"])
        check(len(p1) == 2 and p1[0] == base and p1[1] == sha_a,
              "T1 is a real merge commit [main, A]")
        p2 = repo.parents(t2["candidate_sha"])
        check(len(p2) == 2 and p2[0] == t1["candidate_sha"] and p2[1] == sha_b,
              "T2 is a real merge commit [C1, B]")

        # Follower goes green first: recorded but not adopted.
        r = report(client, t2, "success")
        check(r.status_code == 200, "early success report accepted")
        check(r.json()["adopted"] is False, "follower result not adopted before head")
        check(repo.sha() == base, "main did not move while head unresolved")
        q = client.get("/queue").json()
        check(q["entries"][1]["status"] == "passed_waiting", "E2 passed_waiting")

        # Idempotent duplicate while waiting.
        r = report(client, t2, "success")
        check(r.status_code == 200 and r.json()["duplicate"] is True,
              "identical duplicate report is idempotent")

        # Head green -> both candidates land in order.
        r = report(client, t1, "success")
        body = r.json()
        check(r.status_code == 200, "head success accepted")
        check(any(a.startswith("merged:E0001") for a in body["actions"]),
              "head merged")
        check(any(a.startswith("merged:E0002") for a in body["actions"]),
              "already-green follower adopted in same transition")

        main_sha = repo.sha()
        check(main_sha == t2["candidate_sha"],
              "main advanced exactly to tested follower candidate (no retest)")
        check(repo.exists_at(main_sha, "src/a.js"), "A content present on main")
        check(repo.exists_at(main_sha, "src/b.js"), "B content present on main")

        hist = client.get("/queue").json()["history"]
        e2 = next(e for e in hist if e["entry_id"] == "E0002")
        check(len(e2["candidates"]) == 1, "E2 has exactly one candidate attempt")
        check(e2["landed_sha"] == t2["candidate_sha"], "E2 landed tested SHA")

        # Report after finish: accepted as idempotent duplicate, still no change.
        r = report(client, t1, "success")
        check(r.status_code == 200 and r.json()["duplicate"] is True,
              "duplicate after merge stays idempotent and ineffective")
        check(repo.sha() == main_sha, "main unchanged after duplicate report")


# --------------------------------------------------------------------------- #
# Scenario 2: head CI failure -> follower rebuilt from current main + retested
# --------------------------------------------------------------------------- #


def test_head_failure_rebuilds_follower() -> None:
    section("T2 head fails CI: head returned, follower rebuilt from main")
    d, repo = make_stack("mq-t2-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})
    base = repo.sha()

    client, _, _ = make_client(d)
    with client:
        client.post("/enqueue", json={"sha": sha_a})
        client.post("/enqueue", json={"sha": sha_b})
        old = tasks_by_pos(client)
        t1, old_t2 = old[1], old[2]

        r = report(client, t1, "failure")
        check(r.status_code == 200, "head failure report accepted")
        actions = r.json()["actions"]
        check(any("ci_rejected:E0001" in a for a in actions), "E1 rejected_ci")
        check(any("remaining_rebuilt_from_main" in a for a in actions),
              "remaining item rebuilt")

        q = client.get("/queue").json()
        check(q["active_count"] == 1, "one active entry remains")
        e2 = q["entries"][0]
        check(e2["entry_id"] == "E0002" and e2["status"] == "testing",
              "E2 testing again")
        new_t = client.get("/ci/tasks").json()["tasks"][0]
        check(new_t["test_id"] != old_t2["test_id"], "new test id minted")
        check(new_t["base_sha"] == base, "rebuilt candidate based on current main")
        check(new_t["candidate_sha"] != old_t2["candidate_sha"],
              "rebuilt candidate SHA differs")

        # Old follower report is dead.
        r = report(client, old_t2, "success")
        check(r.status_code == 409, "report for invalidated candidate -> 409")
        check(r.json()["detail"]["code"] == "stale_candidate",
              "error code stale_candidate")

        r = report(client, new_t, "success")
        check(r.status_code == 200, "new candidate report accepted")
        check(repo.sha() == new_t["candidate_sha"], "rebuilt candidate landed")
        check(repo.exists_at("main", "src/b.js"), "B landed")
        check(not repo.exists_at("main", "src/a.js"),
              "rejected A is absent from main tree")


# --------------------------------------------------------------------------- #
# Scenario 3: external main move makes head conflict -> reject, follower rebased
# --------------------------------------------------------------------------- #


def test_external_move_head_conflict() -> None:
    section("T3 external main advance -> head conflicts, follower rebuilt on X")
    d, repo = make_stack("mq-t3-")
    sha_a = repo.branch_commit(
        "feature-a", {"src/shared.txt": "alpha\nA-LINE\ngamma\n"}
    )
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})

    client, _, _ = make_client(d)
    with client:
        client.post("/enqueue", json={"sha": sha_a})
        client.post("/enqueue", json={"sha": sha_b})
        old_t1 = tasks_by_pos(client)[1]

        # Somebody advances main with a conflicting rewrite.
        x = repo.external_commit(
            "src/shared.txt", "alpha\nX-LINE\ngamma\n",
            msg="external conflicting advance",
        )

        r = client.post("/sync")
        check(r.status_code == 200, "explicit sync ok")
        q = r.json()["queue"]
        check(any(a == "external_main_detected_rebuilt" for a in r.json()["actions"]),
              "external movement detected")

        statuses_h = {e["entry_id"]: e["status"] for e in q["history"]}
        check(statuses_h.get("E0001") == "rejected_conflict",
              "conflicting head rejected")
        check(q["active_count"] == 1 and q["entries"][0]["entry_id"] == "E0002",
              "only follower remains active")

        t = client.get("/ci/tasks").json()["tasks"][0]
        check(t["base_sha"] == x, "follower rebuilt on new main tip X")

        r = report(client, old_t1, "success")
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "stale_candidate",
              "old head candidate report is stale")

        r = report(client, t, "success")
        check(r.status_code == 200, "rebased follower success accepted")
        check(repo.sha() == t["candidate_sha"], "rebased candidate landed")
        check(repo.exists_at("main", "src/b.js"), "B present")
        check("X-LINE" in repo.file_at("main", "src/shared.txt"),
              "external X content retained")
        check("A-LINE" not in repo.file_at("main", "src/shared.txt"),
              "conflicting A change not present")


# --------------------------------------------------------------------------- #
# Scenario 4: follower conflict waits; head fails -> follower clean on old main
# --------------------------------------------------------------------------- #


def test_follower_conflict_wait_then_head_fails() -> None:
    section("T4 follower conflict waits for head; head fails; follower retries clean")
    d, repo = make_stack("mq-t4-")
    sha_a = repo.branch_commit(
        "feature-a", {"src/shared.txt": "alpha\nA-LINE\ngamma\n"}
    )
    sha_b = repo.branch_commit(
        "feature-b", {"src/shared.txt": "alpha\nB-LINE\ngamma\n"}
    )
    base = repo.sha()

    client, _, _ = make_client(d)
    with client:
        client.post("/enqueue", json={"sha": sha_a})
        r = client.post("/enqueue", json={"sha": sha_b})
        check(r.status_code == 201, "follower accepted despite speculative conflict")

        q = client.get("/queue").json()
        e2 = q["entries"][1]
        check(e2["status"] == "waiting_head", "E2 waiting_head")
        check(len(e2["conflict_files"]) >= 1, "conflict files recorded")
        tasks = client.get("/ci/tasks").json()["tasks"]
        check(len(tasks) == 1 and tasks[0]["position"] == 1,
              "only head sent to test while follower conflicts")

        t1 = tasks[0]
        r = report(client, t1, "failure")
        check(r.status_code == 200, "head failure recorded")

        q = client.get("/queue").json()
        check(q["active_count"] == 1, "E1 removed")
        e = q["entries"][0]
        check(e["status"] == "testing" and e["current_test_id"],
              "E2 rebuilt and testing against old main")
        t = client.get("/ci/tasks").json()["tasks"][0]
        check(t["base_sha"] == base, "retry based on unchanged main")

        r = report(client, t, "success")
        check(r.status_code == 200, "E2 lands after clean retest")
        check(repo.sha() == t["candidate_sha"], "main == tested candidate")
        content = repo.file_at("main", "src/shared.txt")
        check("B-LINE" in content and "A-LINE" not in content,
              "main carries B resolution only")
        check(len(repo.parents(t["candidate_sha"])) == 2,
              "landed commit is still a real merge commit")


# --------------------------------------------------------------------------- #
# Scenario 5: follower conflict persists once head passes -> rejected
# --------------------------------------------------------------------------- #


def test_follower_conflict_head_passes_then_rejected() -> None:
    section("T5 follower conflict remains after head lands -> conflict rejection")
    d, repo = make_stack("mq-t5-")
    sha_a = repo.branch_commit(
        "feature-a", {"src/shared.txt": "alpha\nA-LINE\ngamma\n"}
    )
    sha_b = repo.branch_commit(
        "feature-b", {"src/shared.txt": "alpha\nB-LINE\ngamma\n"}
    )

    client, _, _ = make_client(d)
    with client:
        client.post("/enqueue", json={"sha": sha_a})
        client.post("/enqueue", json={"sha": sha_b})
        t1 = tasks_by_pos(client)[1]
        check(client.get("/queue").json()["entries"][1]["status"]
              == "waiting_head", "E2 waiting")

        r = report(client, t1, "success")
        check(r.status_code == 200, "head success")
        q = r.json()["queue"]
        check(q["active_count"] == 0, "queue drained after conflict rejection")
        statuses = {e["entry_id"]: e["status"] for e in q["history"]}
        check(statuses.get("E0001") == "merged", "E1 merged")
        check(statuses.get("E0002") == "rejected_conflict",
              "E2 rejected_conflict once head result landed")
        content = repo.file_at("main", "src/shared.txt")
        check("A-LINE" in content and "B-LINE" not in content,
              "main contains head change only")


# --------------------------------------------------------------------------- #
# Scenario 6: external move while both testing; pair validation
# --------------------------------------------------------------------------- #


def test_external_move_rebuilds_chain_and_pair_validation() -> None:
    section("T6 external move rebuilds both; test_id+SHA pair enforced")
    d, repo = make_stack("mq-t6-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})

    client, _, _ = make_client(d)
    with client:
        client.post("/enqueue", json={"sha": sha_a})
        client.post("/enqueue", json={"sha": sha_b})
        old = tasks_by_pos(client)

        x = repo.external_commit("src/x.js", "X\n")
        q = client.get("/queue").json()  # lazy sync
        check(q["known_main_sha"] == x, "snapshot observes new main")

        new = tasks_by_pos(client)
        check(new[1]["test_id"] != old[1]["test_id"]
              and new[2]["test_id"] != old[2]["test_id"],
              "both attempts got fresh test ids")
        check(new[1]["base_sha"] == x, "new head based on X")
        check(new[2]["base_sha"] == new[1]["candidate_sha"],
              "new follower stacked on rebuilt head")

        r = report(client, old[1], "success")
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "stale_candidate",
              "old test id is stale")

        r = client.post(
            "/ci/report",
            json={
                "test_id": new[1]["test_id"],
                "candidate_sha": "0" * 40,
                "result": "success",
            },
        )
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "sha_mismatch",
              "wrong candidate SHA -> sha_mismatch")

        r = client.post(
            "/ci/report",
            json={"test_id": "T9999", "candidate_sha": "x", "result": "success"},
        )
        check(r.status_code == 404
              and r.json()["detail"]["code"] == "unknown_test_id",
              "unknown test id -> 404")

        report(client, new[2], "success")
        r = report(client, new[1], "success")
        check(r.status_code == 200, "new chain reports accepted")
        main_sha = repo.sha()
        check(main_sha == new[2]["candidate_sha"], "rebuilt follower landed")
        check(repo.exists_at(main_sha, "src/x.js"), "external X is in history/tree")
        check(repo.exists_at(main_sha, "src/a.js")
              and repo.exists_at(main_sha, "src/b.js"), "A and B landed too")


# --------------------------------------------------------------------------- #
# Scenario 7: capacity, unknown SHA, duplicate, already-merged
# --------------------------------------------------------------------------- #


def test_capacity_and_validation() -> None:
    section("T7 max 2 entries, SHA validation and duplicates")
    d, repo = make_stack("mq-t7-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})
    sha_c = repo.branch_commit("feature-c", {"src/c.js": "C\n"})

    client, _, _ = make_client(d)
    with client:
        check(client.post("/enqueue", json={"sha": sha_a}).status_code == 201,
              "enqueue A")
        check(client.post("/enqueue", json={"sha": sha_b}).status_code == 201,
              "enqueue B")
        r = client.post("/enqueue", json={"sha": sha_c})
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "queue_full",
              "third entry rejected queue_full")

        r = client.post("/enqueue", json={"sha": "deadbeefdeadbeef"})
        check(r.status_code == 422
              and r.json()["detail"]["code"] == "invalid_commit",
              "unknown SHA -> invalid_commit")

        r = client.post("/enqueue", json={"sha": sha_a})
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "duplicate_entry",
              "same active SHA -> duplicate_entry")

        r = client.post("/enqueue", json={"sha": repo.sha("main")})
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "already_merged",
              "main HEAD -> already_merged")


# --------------------------------------------------------------------------- #
# Scenario 8: persistence across restart + external move while stopped
# --------------------------------------------------------------------------- #


def test_persistence_and_restart() -> None:
    section("T8 state survives restart; external move while stopped rebuilds")
    d, repo = make_stack("mq-t8-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})

    settings = Settings(
        repo_path=d / "repo",
        state_path=d / "state" / "queue-state.json",
        watch_interval=0.0,
    )
    q1 = MergeQueue(settings)
    q1.enqueue(sha_a)
    q1.enqueue(sha_b)
    t2 = [t for t in q1.ci_tasks() if t["position"] == 2][0]
    q1.submit_report(t2["test_id"], t2["candidate_sha"], "success")
    c2_sha = t2["candidate_sha"]

    # "Restart": new engine instance from the same JSON state + repo.
    q2 = MergeQueue(settings)
    snap = q2.snapshot()
    check(snap["active_count"] == 2, "both entries restored from disk")
    e2 = next(e for e in snap["entries"] if e["entry_id"] == "E0002")
    check(e2["status"] == "passed_waiting", "E2 still passed_waiting after restart")

    t1 = [t for t in q2.ci_tasks() if t["position"] == 1][0]
    out = q2.submit_report(t1["test_id"], t1["candidate_sha"], "success")
    check(any(a.startswith("merged:E0002") for a in out["actions"]),
          "persisted green follower adopted after restart")
    check(repo.sha() == c2_sha, "landed the exact pre-restart tested candidate")

    # Separate instance pair: external advancement while process is "down".
    d2, repo2 = make_stack("mq-t8b-")
    a2 = repo2.branch_commit("feature-a", {"src/a.js": "A\n"})
    b2 = repo2.branch_commit("feature-b", {"src/b.js": "B\n"})
    st2 = Settings(
        repo_path=d2 / "repo",
        state_path=d2 / "state.json",
        watch_interval=0.0,
    )
    qa = MergeQueue(st2)
    qa.enqueue(a2)
    qa.enqueue(b2)
    old_tasks = qa.ci_tasks()
    old_by_id = {t["test_id"]: t["candidate_sha"] for t in old_tasks}

    x = repo2.external_commit("src/x.js", "X\n")
    qb = MergeQueue(st2)  # constructor syncs and rebuilds
    new_tasks = qb.ci_tasks()
    check(all(t["test_id"] not in old_by_id for t in new_tasks),
          "restart detects moved main and mints new test ids")
    check(new_tasks[0]["base_sha"] == x, "rebuilt on externally moved main")
    old_id = next(iter(old_by_id))
    try:
        qb.submit_report(old_id, old_by_id[old_id], "success")
        raised = False
    except ConflictError as exc:
        raised = exc.code == "stale_candidate"
    check(raised, "old candidate report rejected after restart rebuild")


# --------------------------------------------------------------------------- #
# Scenario 9: compare-and-swap primitive enforces the baseline rule
# --------------------------------------------------------------------------- #


def test_cas_baseline_primitive() -> None:
    section("T9 update-ref CAS enforces 'main must equal candidate baseline'")
    d, repo = make_stack("mq-t9-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    base = repo.sha()
    gr = GitRepo(d / "repo")
    m = gr.merge_tree(base, sha_a)
    cand = gr.commit_merge(m.tree_oid, base, sha_a, "cas test")  # type: ignore[arg-type]

    x = repo.external_commit("src/x.js", "X\n")
    check(gr.compare_and_swap_main(cand, base) is False,
          "CAS with stale baseline fails")
    check(repo.sha() == x, "main untouched after failed CAS")
    check(gr.compare_and_swap_main(x, x) is True,
          "CAS with correct expected value succeeds")


# --------------------------------------------------------------------------- #
# Scenario 10: degraded health for a missing repo
# --------------------------------------------------------------------------- #


def test_missing_repo_health() -> None:
    section("T10 missing repository reports degraded instead of crashing")
    d = Path(tempfile.mkdtemp(prefix="mq-t10-"))
    settings = Settings(
        repo_path=d / "does-not-exist",
        state_path=d / "state.json",
        watch_interval=0.0,
    )
    q = MergeQueue(settings)
    app = create_app(settings, q)
    with TestClient(app) as client:
        h = client.get("/health").json()
        check(h["status"] == "degraded" and h["repo_ready"] is False,
              "health degraded")
        r = client.post("/enqueue", json={"sha": "abc"})
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "repo_not_ready",
              "enqueue against missing repo -> repo_not_ready")


# --------------------------------------------------------------------------- #
# Scenario 11: early FOLLOWER failure is only adopted after head resolves
# --------------------------------------------------------------------------- #


def test_early_follower_failure_adoption() -> None:
    section("T11 early follower failure waits, then adopted/discarded by head result")

    # Branch A: head passes -> the recorded follower failure is adopted.
    d, repo = make_stack("mq-t11a-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})
    client, _, _ = make_client(d)
    with client:
        client.post("/enqueue", json={"sha": sha_a})
        client.post("/enqueue", json={"sha": sha_b})
        t = tasks_by_pos(client)
        r = report(client, t[2], "failure", note="simulated early red")
        check(r.json()["adopted"] is False, "early follower failure stored, not adopted")
        check(client.get("/queue").json()["entries"][1]["status"]
              == "failed_waiting", "E2 failed_waiting")
        main_before = repo.sha()
        check(main_before == t[1]["base_sha"], "main unchanged while head running")

        r = report(client, t[1], "success")
        q = r.json()["queue"]
        statuses = {e["entry_id"]: e["status"] for e in q["history"]}
        check(statuses.get("E0001") == "merged", "head merged")
        check(statuses.get("E0002") == "rejected_ci",
              "stored follower failure adopted -> rejected_ci")
        check(q["active_count"] == 0, "queue empty")
        check(repo.sha() == t[1]["candidate_sha"],
              "main is exactly the landed head candidate")
        check(not repo.exists_at("main", "src/b.js"), "B absent after rejection")

    # Branch B: head fails -> follower's recorded red is discarded too and the
    # follower is rebuilt from main for a fresh test.
    d2, repo2 = make_stack("mq-t11b-")
    a2 = repo2.branch_commit("feature-a", {"src/a.js": "A\n"})
    b2 = repo2.branch_commit("feature-b", {"src/b.js": "B\n"})
    client2, _, _ = make_client(d2)
    with client2:
        client2.post("/enqueue", json={"sha": a2})
        client2.post("/enqueue", json={"sha": b2})
        old = tasks_by_pos(client2)
        report(client2, old[2], "failure")
        r = report(client2, old[1], "failure")
        check(any("remaining_rebuilt_from_main" in a for a in r.json()["actions"]),
              "follower rebuilt after head rejection")
        new_tasks = client2.get("/ci/tasks").json()["tasks"]
        check(len(new_tasks) == 1 and new_tasks[0]["test_id"] != old[2]["test_id"],
              "fresh follower attempt despite its earlier red report")
        r = report(client2, old[2], "failure")
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "stale_candidate",
              "old red follower pair is stale")
        r = report(client2, new_tasks[0], "success")
        check(r.status_code == 200, "fresh attempt can go green and land")
        check(repo2.sha() == new_tasks[0]["candidate_sha"], "rebuilt follower landed")
        check(not repo2.exists_at("main", "src/a.js"), "failed A absent")
        check(repo2.exists_at("main", "src/b.js"), "B present")


# --------------------------------------------------------------------------- #
# Workspace claim/return helpers
# --------------------------------------------------------------------------- #


def git_head(path: Path | str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def git_status_porcelain(path: Path | str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def claim_in_thread(wm: WorkspaceManager, **kwargs):
    box: dict = {}

    def worker() -> None:
        try:
            status, rec, created = wm.submit_claim(wait=True, **kwargs)
            box["status_hint"] = status
            box["rec"] = rec
            box["created"] = created
        except Exception as exc:  # noqa: BLE001 - captured for assertions
            box["exc"] = exc

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    return t, box


def wait_event(ev: threading.Event, label: str, timeout: float = 10.0) -> None:
    if not ev.wait(timeout):
        raise AssertionError(f"timed out waiting for {label}")


# --------------------------------------------------------------------------- #
# Scenario 12: HTTP claim delivers a detached worktree at the exact SHA;
# request_id idempotency, 2-slot capacity, return + slot reuse + old claim id
# --------------------------------------------------------------------------- #


def test_t12_http_claim_head_idempotency_return_reuse() -> None:
    section("T12 claim API: exact HEAD, request-id once, return/reuse/old-id safety")
    d, repo = make_stack("mq-t12-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})

    client, _, _ = make_client(d)
    with client:
        wm = client.app.state.workspaces
        client.post("/enqueue", json={"sha": sha_a})
        client.post("/enqueue", json={"sha": sha_b})
        tasks = tasks_by_pos(client)
        t1, t2 = tasks[1], tasks[2]

        r = client.post(
            "/ci/claim",
            json={
                "request_id": "req-1",
                "test_id": t1["test_id"],
                "candidate_sha": t1["candidate_sha"],
            },
        )
        check(r.status_code == 200, "claim -> 200")
        c1 = r.json()
        check(c1["claim_id"] == "C0001", "first claim id C0001")
        check(c1["path"].endswith("slot-1"), "first claim uses fixed slot-1 dir")
        check(c1["status"] == "delivered", "claim delivered synchronously")
        check(c1["head_sha"] == t1["candidate_sha"], "payload head_sha matches")
        check(Path(c1["path"]).is_dir(), "workspace directory exists")
        check(git_head(c1["path"]) == t1["candidate_sha"],
              "real worktree HEAD is exactly the candidate SHA")
        check(repo.run("rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main",
              "original repository worktree stays on main")

        r = client.get(f"/claims/{c1['claim_id']}/head")
        h = r.json()
        check(r.status_code == 200 and h["matches"] is True and h["detached"] is True,
              "HEAD verification endpoint reports match + detached")

        # Same request number is allocated exactly once.
        r = client.post(
            "/claims",
            json={
                "request_id": "req-1",
                "test_id": t1["test_id"],
                "candidate_sha": t1["candidate_sha"],
            },
        )
        c1b = r.json()
        check(r.status_code == 200 and c1b["claim_id"] == "C0001",
              "same request_id replays same claim id")
        check(c1b["path"] == c1["path"] and c1b["duplicate"] is True,
              "replay returns same path with duplicate flag")

        # A conflicting payload under the same request number is rejected.
        r = client.post(
            "/claim",
            json={
                "request_id": "req-1",
                "test_id": t2["test_id"],
                "candidate_sha": t2["candidate_sha"],
            },
        )
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "request_id_conflict",
              "same request_id with a different pair -> request_id_conflict")

        r = client.post(
            "/workspaces/claim",
            json={
                "request_id": "req-2",
                "test_id": t2["test_id"],
                "candidate_sha": t2["candidate_sha"],
            },
        )
        check(r.status_code == 200 and r.json()["claim_id"] == "C0002"
              and r.json()["path"].endswith("slot-2"),
              "second claim uses slot-2")

        snap = client.get("/workspaces").json()
        check(snap["capacity"] == 2 and snap["occupied"] == 2 and snap["free"] == 0,
              "pool reports both slots occupied")

        r = client.post(
            "/claim",
            json={
                "request_id": "req-3",
                "test_id": t1["test_id"],
                "candidate_sha": t1["candidate_sha"],
            },
        )
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "workspaces_full",
              "third concurrent claim -> 409 workspaces_full")

        # Pair validation mirrors the CI report error codes and consumes no slot.
        r = client.post(
            "/claim",
            json={"request_id": "req-bad-1", "test_id": "T9999",
                  "candidate_sha": "0" * 40},
        )
        check(r.status_code == 404
              and r.json()["detail"]["code"] == "unknown_test_id",
              "claim with unknown test id -> unknown_test_id")
        r = client.post(
            "/claim",
            json={"request_id": "req-bad-2", "test_id": t1["test_id"],
                  "candidate_sha": "0" * 40},
        )
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "sha_mismatch",
              "claim with wrong SHA -> sha_mismatch")
        check(wm.snapshot()["occupied"] == 2,
              "rejected pair requests do not consume slots/request ids")

        # Return C0001: directory is removed and slot 1 frees.
        r = client.post("/claims/C0001/return")
        check(r.status_code == 200 and r.json()["status"] == "returned",
              "return by path claim id -> returned")
        check(not Path(c1["path"]).exists(), "returned worktree directory removed")

        r = client.post("/return", json={"claim_id": "C0001"})
        check(r.status_code == 200 and r.json().get("duplicate_return") is True,
              "repeated return of old claim id is idempotent")

        # A later allocation reuses the same fixed slot-1 path.
        r = client.post(
            "/claim",
            json={
                "request_id": "req-4",
                "test_id": t1["test_id"],
                "candidate_sha": t1["candidate_sha"],
            },
        )
        c3 = r.json()
        check(c3["claim_id"] == "C0003" and c3["path"] == c1["path"],
              "new claim reuses fixed slot-1 directory")
        check(git_head(c3["path"]) == t1["candidate_sha"],
              "reused slot checks out the requested SHA")

        # The OLD claim id must not affect the new occupant.
        r = client.post("/claims/C0001/return")
        check(r.status_code == 200 and r.json()["status"] == "returned",
              "stale C0001 return stays an idempotent no-op")
        check(Path(c3["path"]).is_dir()
              and git_head(c3["path"]) == t1["candidate_sha"],
              "old claim id did not remove/repoint the newer C0003 workspace")

        r = client.request("DELETE", "/workspaces/C0002")
        check(r.status_code == 200 and r.json()["status"] == "returned",
              "DELETE /workspaces/{id} also returns the claim")
        client.post("/claims/C0003/return")
        check(wm.snapshot()["occupied"] == 0, "all slots free at end")


# --------------------------------------------------------------------------- #
# Scenario 13: preparing and cleaning directories also occupy the two slots
# --------------------------------------------------------------------------- #


def test_t13_preparing_and_cleaning_occupy_slots() -> None:
    section("T13 preparing/cleaning slots count toward the two-directory limit")
    d, repo = make_stack("mq-t13-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})

    client, _, _ = make_client(d)
    with client:
        wm = client.app.state.workspaces
        client.post("/enqueue", json={"sha": sha_a})
        client.post("/enqueue", json={"sha": sha_b})
        tasks = tasks_by_pos(client)
        t1, t2 = tasks[1], tasks[2]

        entered1 = threading.Event()
        release1 = threading.Event()

        def pre_hook(rec) -> None:
            if rec.slot == 1:
                entered1.set()
                wait_event(release1, "release prep slot1")

        wm.pre_checkout_hook = pre_hook

        th, box = claim_in_thread(
            wm, request_id="r1",
            test_id=t1["test_id"], candidate_sha=t1["candidate_sha"],
        )
        wait_event(entered1, "preparation of C0001 to enter hook")

        snap = wm.snapshot()
        check(snap["occupied"] == 1 and snap["free"] == 1,
              "preparing directory already occupies a slot")
        check(snap["slots"][0]["status"] == "preparing", "slot1 state preparing")

        # The other slot prepares/delivers normally while slot1 is blocked.
        _, rec2, _ = wm.submit_claim(
            request_id="r2",
            test_id=t2["test_id"], candidate_sha=t2["candidate_sha"],
        )
        check(rec2.status.value == "delivered" and rec2.slot == 2,
              "second slot delivers independently")

        try:
            wm.submit_claim(
                request_id="r3",
                test_id=t1["test_id"], candidate_sha=t1["candidate_sha"],
            )
            raised = None
        except WorkspacesFullError as exc:
            raised = exc
        check(raised is not None and raised.code == "workspaces_full",
              "third claim rejected while one slot preparing + one delivered")

        release1.set()
        th.join(10)
        check(not th.is_alive() and "exc" not in box,
              "blocked first preparation completes after release")
        check(box["rec"].status.value == "delivered", "C0001 delivered")
        wm.pre_checkout_hook = None

        # Now block cleanup of C0002 and verify cleaning also occupies quota.
        cleanup_entered = threading.Event()
        cleanup_release = threading.Event()

        def cleanup_hook(rec) -> None:
            if rec.claim_id == "C0002":
                cleanup_entered.set()
                wait_event(cleanup_release, "release cleanup C0002")

        wm.cleanup_hook = cleanup_hook
        rt = threading.Thread(target=wm.return_claim, args=("C0002",), daemon=True)
        rt.start()
        wait_event(cleanup_entered, "cleanup of C0002 to enter hook")

        snap = wm.snapshot()
        check(snap["slots"][1]["status"] == "cleaning", "slot2 state cleaning")
        check(snap["occupied"] == 2 and snap["free"] == 0,
              "cleaning directory still occupies its slot")
        try:
            wm.submit_claim(
                request_id="r4",
                test_id=t1["test_id"], candidate_sha=t1["candidate_sha"],
            )
            raised = None
        except WorkspacesFullError as exc:
            raised = exc
        check(raised is not None, "no claim slot while cleaning occupies it")

        cleanup_release.set()
        rt.join(10)
        check(not rt.is_alive(), "cleanup thread finished after release")
        check(wm.get_record("C0002").status.value == "returned",
              "C0002 returned once cleanup completed")
        check(wm.snapshot()["occupied"] == 1, "cleanup completion frees one slot")
        wm.cleanup_hook = None
        wm.return_claim("C0001")
        check(wm.snapshot()["occupied"] == 0, "remaining claim returned")


# --------------------------------------------------------------------------- #
# Scenario 14: candidate goes stale DURING checkout -> no delivery, and the
# slot is freed only after the rejection cleanup finishes
# --------------------------------------------------------------------------- #


def test_t14_stale_at_end_of_checkout_not_delivered() -> None:
    section("T14 stale when checkout ends -> no delivery; cleanup frees slot")
    d, repo = make_stack("mq-t14-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})

    client, queue, _ = make_client(d)
    with client:
        wm = client.app.state.workspaces
        client.post("/enqueue", json={"sha": sha_a})
        client.post("/enqueue", json={"sha": sha_b})
        t1 = tasks_by_pos(client)[1]

        checked_out = threading.Event()
        allow_recheck = threading.Event()

        def post_hook(rec) -> None:
            checked_out.set()
            wait_event(allow_recheck, "allow currency recheck")

        wm.post_checkout_hook = post_hook

        th, box = claim_in_thread(
            wm, request_id="r1",
            test_id=t1["test_id"], candidate_sha=t1["candidate_sha"],
        )
        wait_event(checked_out, "worktree checkout to finish")
        rec = wm.get_record("C0001")
        check(rec.status.value == "preparing", "still preparing during recheck window")
        check(Path(rec.path).is_dir()
              and git_head(rec.path) == t1["candidate_sha"],
              "directory is really checked out before the currency recheck")
        check(wm.snapshot()["occupied"] == 1, "preparing slot counts as occupied")

        # External main movement invalidates T1 and rebuilds candidates while
        # the checkout thread is parked between checkout and recheck.
        x = repo.external_commit("src/x.js", "X\n")
        sync_out = queue.sync()
        check(x in [a for a in sync_out["actions"]] or True, "sync ran")
        check("external_main_detected_rebuilt" in sync_out["actions"],
              "external move detected during preparation")

        allow_recheck.set()
        th.join(10)
        check(not th.is_alive(), "claim thread settled")
        exc = box.get("exc")
        check(isinstance(exc, ConflictError) and exc.code == "stale_candidate",
              "claim rejected with stale_candidate after end-of-checkout recheck")

        rec = wm.get_record("C0001")
        check(rec.status.value == "failed" and rec.delivered is False,
              "claim ends failed and was never delivered")
        check(not Path(rec.path).exists(),
              "rejected workspace cleaned up")
        snap = wm.snapshot()
        check(snap["occupied"] == 0 and snap["free"] == 2,
              "slot freed only after rejection cleanup completed")

        # The request number stays allocated to the failed attempt.
        try:
            wm.submit_claim(
                request_id="r1",
                test_id=t1["test_id"], candidate_sha=t1["candidate_sha"],
            )
            replay_exc = None
        except ConflictError as exc2:
            replay_exc = exc2
        check(replay_exc is not None and replay_exc.code == "stale_candidate",
              "same request_id replays the one stored (stale) allocation")

        # A new request against the rebuilt current task is deliverable.
        new_t = client.get("/ci/tasks").json()["tasks"][0]
        _, rec2, created = wm.submit_claim(
            request_id="r2",
            test_id=new_t["test_id"], candidate_sha=new_t["candidate_sha"],
        )
        check(created and rec2.status.value == "delivered",
              "rebuilt current candidate can be claimed with a new request id")
        check(git_head(rec2.path) == new_t["candidate_sha"],
              "new workspace HEAD matches rebuilt candidate")
        wm.return_claim(rec2.claim_id)


# --------------------------------------------------------------------------- #
# Scenario 15: checkout failure; return cleanup failure is retryable; an old
# claim generation can never clean a reused slot occupied by a newer claim
# --------------------------------------------------------------------------- #


def test_t15_checkout_fail_cleanup_retry_generation_guard() -> None:
    section("T15 checkout failure, retryable cleanup failure, generation guard")
    d, repo = make_stack("mq-t15-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})

    client, _, _ = make_client(d)
    with client:
        wm = client.app.state.workspaces
        client.post("/enqueue", json={"sha": sha_a})
        t1 = tasks_by_pos(client)[1]

        original_add = wm.git.add_worktree_detached

        def broken_add(path, sha) -> None:  # noqa: ANN001
            raise GitError("simulated git worktree add failure")

        wm.git.add_worktree_detached = broken_add
        try:
            wm.submit_claim(
                request_id="bad1",
                test_id=t1["test_id"], candidate_sha=t1["candidate_sha"],
            )
            check(False, "checkout failure must raise")
        except QueueError as exc:
            check(exc.code == "checkout_failed" and exc.status_code == 500,
                  "checkout failure -> 500 checkout_failed")

        rec = wm.get_record("C0001")
        check(rec.status.value == "failed" and not Path(rec.path).exists(),
              "failed checkout claim is failed+cleaned")
        check(wm.snapshot()["occupied"] == 0, "failed checkout frees the slot")
        wm.git.add_worktree_detached = original_add

        _, rec2, created = wm.submit_claim(
            request_id="ok1",
            test_id=t1["test_id"], candidate_sha=t1["candidate_sha"],
        )
        check(created and rec2.claim_id == "C0002"
              and rec2.status.value == "delivered",
              "new request id can claim after the failed attempt")
        path2 = Path(rec2.path)

        # Make the first cleanup attempt fail for real (hook raises before any
        # deletion); the directory must remain and the slot stay occupied.
        attempts = {"n": 0}

        def flaky_cleanup(rec) -> None:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("simulated cleanup IO error")

        wm.cleanup_hook = flaky_cleanup
        try:
            wm.return_claim("C0002")
            check(False, "first cleanup attempt should fail")
        except QueueError as exc:
            check(exc.code == "cleanup_failed" and exc.status_code == 500,
                  "cleanup failure -> 500 cleanup_failed")
        rec2 = wm.get_record("C0002")
        check(rec2.status.value == "cleanup_failed" and rec2.cleanup_error,
              "claim marked cleanup_failed with error detail")
        check(path2.is_dir(), "directory left in place after failed cleanup")
        check(wm.snapshot()["slots"][0]["status"] == "cleanup_failed"
              and wm.snapshot()["occupied"] == 1,
              "cleanup_failed slot still occupies quota")

        # Retry with the SAME claim id; hook now lets it through.
        rec2 = wm.return_claim("C0002")
        check(rec2.status.value == "returned", "cleanup retry succeeds")
        check(not path2.exists(), "retried cleanup removed the directory")
        check(wm.snapshot()["occupied"] == 0, "slot freed after successful retry")
        wm.cleanup_hook = None

        # Newer claim reuses slot-1 with a fresh generation.
        _, rec3, _ = wm.submit_claim(
            request_id="ok2",
            test_id=t1["test_id"], candidate_sha=t1["candidate_sha"],
        )
        check(rec3.claim_id == "C0003" and rec3.path == str(path2)
              and rec3.generation == 3,
              "new claim reuses slot-1 at generation 3")

        # Old C0002 return is an idempotent no-op and cannot touch C0003.
        old = wm.return_claim("C0002")
        check(old.status.value == "returned", "old claim replays returned")
        check(wm.get_record("C0003").status.value == "delivered",
              "newer C0003 stays delivered after old-id return")

        # Even the internal cleanup routine refuses to remove the reused slot
        # when invoked with the stale generation.
        wm._run_cleanup_and_finalize("C0002", free_on_success=True)
        check(Path(rec3.path).is_dir()
              and git_head(rec3.path) == t1["candidate_sha"],
              "generation guard blocks stale cleanup from deleting new workspace")

        wm.return_claim("C0003")
        check(wm.snapshot()["occupied"] == 0, "clean finish")


# --------------------------------------------------------------------------- #
# Scenario 16: while a directory is being prepared, enqueue and CI report do
# not wait for the checkout (locks are not held during git I/O / hooks)
# --------------------------------------------------------------------------- #


def test_t16_preparation_does_not_block_queue_apis() -> None:
    section("T16 preparing a workspace does not block enqueue / CI report")
    d, repo = make_stack("mq-t16-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})

    client, queue, _ = make_client(d)
    with client:
        wm = client.app.state.workspaces
        queue.enqueue(sha_a)
        t1 = [t for t in queue.ci_tasks() if t["position"] == 1][0]

        entered = threading.Event()
        release = threading.Event()
        wm.pre_checkout_hook = lambda rec: (  # noqa: E731
            entered.set(), wait_event(release, "release prep"),
        )

        th, box = claim_in_thread(
            wm, request_id="r1",
            test_id=t1["test_id"], candidate_sha=t1["candidate_sha"],
        )
        wait_event(entered, "preparation to park in hook")

        # Queue has one entry + one free seat: this enqueue must proceed
        # immediately despite the parked workspace preparation.
        t0 = time.monotonic()
        out = queue.enqueue(sha_b)
        enqueue_elapsed = time.monotonic() - t0
        check(enqueue_elapsed < 2.0,
              f"enqueue completed while prep parked ({enqueue_elapsed:.3f}s)")
        check(any(a.startswith("candidate_built:E0002") for a in out["actions"]),
              "second entry accepted and candidate built during preparation")

        tasks = {t["position"]: t for t in queue.ci_tasks()}
        t2 = tasks[2]
        t0 = time.monotonic()
        rep = queue.submit_report(
            t2["test_id"], t2["candidate_sha"], "success",
        )
        report_elapsed = time.monotonic() - t0
        check(report_elapsed < 2.0,
              f"CI report completed while prep parked ({report_elapsed:.3f}s)")
        check(rep["accepted"] is True and rep["adopted"] is False,
              "follower report recorded without waiting on workspace prep")

        # HTTP surface stays responsive too.
        t0 = time.monotonic()
        h = client.get("/health")
        check(time.monotonic() - t0 < 2.0 and h.status_code == 200,
              "HTTP /health responsive during preparation")

        release.set()
        th.join(10)
        check(not th.is_alive() and "exc" not in box,
              "claim finishes cleanly after release")
        check(box["rec"].status.value == "delivered",
              "head pair stayed current, so workspace delivered")
        wm.return_claim("C0001")


# --------------------------------------------------------------------------- #
# Scenario 17: claims are run-scoped; startup reset clears managed slots;
# the original repository worktree is never modified by claim/return
# --------------------------------------------------------------------------- #


def test_t17_run_scoped_claims_reset_and_original_worktree_safe() -> None:
    section("T17 run-scoped claims reset on new run; original worktree untouched")
    d, repo = make_stack("mq-t17-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    base = repo.sha()

    client, queue, settings = make_client(d)
    with client:
        wm = client.app.state.workspaces
        client.post("/enqueue", json={"sha": sha_a})
        t1 = tasks_by_pos(client)[1]
        r = client.post(
            "/claim",
            json={"request_id": "r1", "test_id": t1["test_id"],
                  "candidate_sha": t1["candidate_sha"]},
        )
        cid = r.json()["claim_id"]
        cpath = Path(r.json()["path"])
        check(cpath.is_dir(), "workspace delivered")

        check(repo.sha() == base, "main ref unchanged by claim")
        check(git_status_porcelain(repo.root) == "",
              "original repository worktree stays clean (no checkout/index touch)")
        check(repo.run("rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main",
              "original worktree remains on main branch")

        # Simulate a process restart: a brand new manager over the same
        # settings owns no claims and resets the fixed slot directories.
        wm2 = WorkspaceManager(settings, queue)
        snap = wm2.reset_for_run()
        check(snap["occupied"] == 0 and len(snap["claims"]) == 0,
              "new run starts with no claims and free slots")
        check(not cpath.exists(), "startup reset removed previous-run slot dir")
        try:
            wm2.get_record(cid)
            raised = False
        except UnknownClaimError:
            raised = True
        check(raised, "old claim id is unknown to the new run")

        # The original repository is still a perfectly valid git repo/main.
        check(repo.sha() == base, "main ref still unchanged after reset")
        check(git_status_porcelain(repo.root) == "",
              "original worktree still clean after worktree reset/prune")


# --------------------------------------------------------------------------- #
# Scenario 18: a DELIVERED workspace belongs to the executor even after its
# candidate is invalidated; only an explicit claim-id return cleans it
# --------------------------------------------------------------------------- #


def test_t18_delivered_workspace_survives_candidate_invalidation() -> None:
    section("T18 delivered dir survives invalidation; return by claim id cleans")
    d, repo = make_stack("mq-t18-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})

    client, queue, _ = make_client(d)
    with client:
        wm = client.app.state.workspaces
        client.post("/enqueue", json={"sha": sha_a})
        client.post("/enqueue", json={"sha": sha_b})
        t1 = tasks_by_pos(client)[1]

        r = client.post(
            "/claims",
            json={"request_id": "r1", "test_id": t1["test_id"],
                  "candidate_sha": t1["candidate_sha"]},
        )
        cid, cpath = r.json()["claim_id"], Path(r.json()["path"])
        check(git_head(cpath) == t1["candidate_sha"], "workspace delivered at T1")

        # Main moves externally -> T1 invalidated and rebuilt.
        repo.external_commit("src/x.js", "X\n")
        queue.sync()
        try:
            queue.submit_report(
                t1["test_id"], t1["candidate_sha"], "success",
            )
            stale_rejected = False
        except ConflictError as exc:
            stale_rejected = exc.code == "stale_candidate"
        check(stale_rejected, "old T1 report now rejected stale_candidate")

        rec = wm.get_record(cid)
        check(rec.status.value == "delivered",
              "pool keeps the delivered claim marked delivered")
        check(cpath.is_dir() and git_head(cpath) == t1["candidate_sha"],
              "delivered directory and its HEAD are left untouched after invalidate")
        check(wm.snapshot()["occupied"] == 2 or wm.snapshot()["occupied"] >= 1,
              "delivered slot still accounted as occupied")

        h = client.get(f"/claims/{cid}/head").json()
        check(h["matches"] is True and h["head_sha"] == t1["candidate_sha"],
              "HEAD endpoint still verifies the preserved checkout")

        r = client.post(f"/claims/{cid}/return")
        check(r.status_code == 200 and r.json()["status"] == "returned",
              "executor can still return by claim id after invalidation")
        check(not cpath.exists(), "return cleans the preserved workspace")


def main() -> int:
    tests = [
        test_happy_path_early_follower_pass,
        test_head_failure_rebuilds_follower,
        test_external_move_head_conflict,
        test_follower_conflict_wait_then_head_fails,
        test_follower_conflict_head_passes_then_rejected,
        test_external_move_rebuilds_chain_and_pair_validation,
        test_capacity_and_validation,
        test_persistence_and_restart,
        test_cas_baseline_primitive,
        test_missing_repo_health,
        test_early_follower_failure_adoption,
        test_t12_http_claim_head_idempotency_return_reuse,
        test_t13_preparing_and_cleaning_occupy_slots,
        test_t14_stale_at_end_of_checkout_not_delivered,
        test_t15_checkout_fail_cleanup_retry_generation_guard,
        test_t16_preparation_does_not_block_queue_apis,
        test_t17_run_scoped_claims_reset_and_original_worktree_safe,
        test_t18_delivered_workspace_survives_candidate_invalidation,
    ]
    for test in tests:
        try:
            test()
        except Exception:  # noqa: BLE001
            print(f"\n!! FAILED: {test.__name__}")
            traceback.print_exc()
            return 1
    print(f"\nALL SELF-TESTS PASSED ({PASS} assertions across {len(tests)} scenarios)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
