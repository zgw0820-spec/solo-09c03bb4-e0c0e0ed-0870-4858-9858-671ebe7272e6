#!/usr/bin/env python3
"""End-to-end workspace claim/return walkthrough (standard library only).

Run against a service started locally or via Docker Compose:

    python3 scripts/demo_workspaces.py
    python3 scripts/demo_workspaces.py --base-url http://127.0.0.1:8000

It enqueues a sample feature, claims one of the two CI workspaces with a
caller-generated request id, verifies the worktree HEAD *through the API*
(and directly via git when the returned path is visible locally), replays
the same request id to prove one-request-one-allocation, then returns the
claim and shows slot reuse / idempotent old-claim return.

Inside the Compose container you can additionally run:

    docker compose exec merge-queue git -C /data/workspaces/slot-1 rev-parse HEAD
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def http_call(base_url: str, method: str, path: str, body=None, timeout: float = 30.0):
    url = base_url.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    curl = f"curl -sS -X {method} {url}"
    if body is not None:
        curl += f" -H 'Content-Type: application/json' -d '{json.dumps(body)}'"
    print(f"\n$ {curl}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        status = exc.code
        payload = json.loads(exc.read().decode("utf-8"))
    shown = json.dumps(payload, indent=2, ensure_ascii=False)
    if len(shown) > 5000:
        shown = shown[:5000] + "\n... (truncated)"
    print(f"<- HTTP {status}\n{shown}")
    return status, payload


def git_sha(repo: Path, ref: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def git_head_local(path: str) -> str | None:
    if not Path(path).exists():
        return None
    proc = subprocess.run(
        ["git", "-C", path, "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def wait_for_health(base_url: str, timeout_s: float = 20.0) -> dict:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        try:
            status, payload = http_call(base_url, "GET", "/health")
            if status == 200 and payload.get("repo_ready"):
                return payload
            last = payload
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
        time.sleep(0.5)
    raise SystemExit(f"service at {base_url} not ready: {last}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--repo", type=Path, default=Path("./sample-repo"))
    parser.add_argument("--ref", default="feature-clean-a")
    args = parser.parse_args()

    wait_for_health(args.base_url)

    sha = git_sha(args.repo.resolve(), args.ref)
    print(f"\n>> enqueuing {args.ref} = {sha[:12]}")
    status, _ = http_call(args.base_url, "POST", "/enqueue", {"sha": sha})
    if status not in (200, 201, 409):
        raise SystemExit(f"unexpected enqueue status {status}")

    _, tasks_doc = http_call(args.base_url, "GET", "/ci/tasks?pending=true")
    tasks = tasks_doc["tasks"]
    if not tasks:
        # Maybe everything was already reported/merged in a previous run.
        _, tasks_doc = http_call(args.base_url, "GET", "/ci/tasks")
        tasks = tasks_doc["tasks"]
    if not tasks:
        raise SystemExit("no /ci/tasks pair available to claim; reset state/repo")
    task = tasks[0]
    test_id, candidate_sha = task["test_id"], task["candidate_sha"]
    print(f">> using pair {test_id} / {candidate_sha[:12]}")

    request_id = f"demo-{int(time.time())}"
    status, claim = http_call(
        args.base_url,
        "POST",
        "/ci/claim",
        {
            "request_id": request_id,
            "test_id": test_id,
            "candidate_sha": candidate_sha,
        },
        timeout=60,
    )
    assert status == 200, f"claim failed: {status} {claim}"
    claim_id = claim["claim_id"]
    path = claim["path"]
    assert claim["head_sha"] == candidate_sha
    print(f">> claimed {claim_id} -> {path}")

    # Idempotent replay of the same request number.
    status, replay = http_call(
        args.base_url,
        "POST",
        "/claims",
        {
            "request_id": request_id,
            "test_id": test_id,
            "candidate_sha": candidate_sha,
        },
    )
    assert status == 200 and replay["claim_id"] == claim_id and replay.get("duplicate")
    print(">> OK: same request_id replays the same claim exactly once")

    # HEAD verification over the API (works from the host even for container paths).
    status, head = http_call(args.base_url, "GET", f"/claims/{claim_id}/head")
    assert status == 200 and head["matches"] is True
    print(">> OK: API HEAD verification matches the candidate SHA")

    local_head = git_head_local(path)
    if local_head is not None:
        assert local_head == candidate_sha
        print(f">> OK: local git -C {path} rev-parse HEAD == {local_head[:12]}")
    else:
        print(
            f">> path {path} not visible from this host (e.g. container path);\n"
            "   verify inside the container with:\n"
            f"   docker compose exec merge-queue git -C {path} rev-parse HEAD"
        )

    _, slots = http_call(args.base_url, "GET", "/workspaces")
    assert slots["capacity"] == 2

    # Return and replay.
    status, returned = http_call(
        args.base_url, "POST", f"/claims/{claim_id}/return"
    )
    assert status == 200 and returned["status"] == "returned"
    status, again = http_call(
        args.base_url, "POST", "/return", {"claim_id": claim_id}
    )
    assert status == 200 and again.get("duplicate_return") is True
    print(">> OK: returned; repeated old-claim return is an idempotent no-op")

    print("\nWORKSPACE DEMO COMPLETED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
