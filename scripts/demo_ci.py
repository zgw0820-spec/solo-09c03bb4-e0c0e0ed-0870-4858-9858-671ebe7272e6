#!/usr/bin/env python3
"""Simulated CI + API walkthrough for the merge queue.

Only uses the Python standard library, so it can run on the host without
installing FastAPI dependencies:

    # 1) reset the sample repo + state and start the service
    scripts/create_sample_repo.sh ./sample-repo
    MQ_REPO_PATH=./sample-repo MQ_STATE_PATH=./.mq-data/demo.json \\
        /tmp/mqvenv/bin/uvicorn app.main:app --port 8000

    # 2) in another terminal:
    python3 scripts/demo_ci.py
    python3 scripts/demo_ci.py --scenario rebuild

It prints every HTTP request (in curl form) and response, including the
(test_id, candidate_sha) pair CI is expected to use for its callback.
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


def http_call(base_url: str, method: str, path: str, body=None):
    url = base_url.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    curl = f"curl -sS -X {method} {url}"
    if body is not None:
        curl += f" -H 'Content-Type: application/json' -d '{json.dumps(body)}'"
    print(f"\n$ {curl}")

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.status
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        status = exc.code
        payload = json.loads(exc.read().decode("utf-8"))

    shown = json.dumps(payload, indent=2, ensure_ascii=False)
    if len(shown) > 6000:
        shown = shown[:6000] + "\n... (truncated)"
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


def tasks_by_position(base_url: str) -> dict[int, dict]:
    _, payload = http_call(base_url, "GET", "/ci/tasks?pending=true")
    return {t["position"]: t for t in payload["tasks"]}


def report(base_url: str, task: dict, result: str, note: str):
    return http_call(
        base_url,
        "POST",
        "/ci/report",
        {
            "test_id": task["test_id"],
            "candidate_sha": task["candidate_sha"],
            "result": result,
            "note": note,
        },
    )


def scenario_happy(base_url: str, repo: Path) -> None:
    print("\n########## SCENARIO 1: speculative stack + early follower pass ##########")
    sha_a = git_sha(repo, "feature-clean-a")
    sha_b = git_sha(repo, "feature-clean-b")
    print(f"submitting {sha_a[:10]} (A), {sha_b[:10]} (B)")

    http_call(base_url, "POST", "/enqueue", {"sha": sha_a})
    http_call(base_url, "POST", "/enqueue", {"sha": sha_b})

    tasks = tasks_by_position(base_url)
    t1, t2 = tasks[1], tasks[2]
    print(
        f"\n>> CI fetched pairs: head={t1['test_id']}/{t1['candidate_sha'][:10]} "
        f"follower={t2['test_id']}/{t2['candidate_sha'][:10]}"
    )

    # Simulate the follower finishing first (speculative testing).
    report(base_url, t2, "success", "simulated CI: follower green before head")
    # Head goes green; the stored follower result is adopted without retest.
    report(base_url, t1, "success", "simulated CI: head green")

    _, queue = http_call(base_url, "GET", "/queue")
    main_sha = queue["main_sha"]
    print(f"\n>> final main: {main_sha}")
    print(f">> expected  : {t2['candidate_sha']} (untested-new-merge? no, exact pair)")
    assert main_sha == t2["candidate_sha"], "main must equal the tested follower candidate"
    print(">> OK: main advanced exactly to the follower candidate already tested.")


def scenario_rebuild(base_url: str, repo: Path) -> None:
    print("\n########## SCENARIO 2: head fails -> follower rebuilt from main ##########")
    sha_c = git_sha(repo, "feature-extra-c")
    sha_r = git_sha(repo, "feature-readme")

    http_call(base_url, "POST", "/enqueue", {"sha": sha_c})
    http_call(base_url, "POST", "/enqueue", {"sha": sha_r})

    old = tasks_by_position(base_url)
    t1, old_t2 = old[1], old[2]

    report(base_url, t1, "failure", "simulated CI: head red")

    # The old follower pair must now be rejected as stale.
    status, payload = report(
        base_url, old_t2, "success", "late report against discarded candidate"
    )
    assert status == 409 and payload["detail"]["code"] == "stale_candidate"

    # A fresh attempt exists and CI reports against the NEW pair.
    new_tasks = tasks_by_position(base_url)
    assert len(new_tasks) == 1 and 1 in new_tasks
    new_t = new_tasks[1]
    assert new_t["test_id"] != old_t2["test_id"]
    report(base_url, new_t, "success", "simulated CI: rebuilt follower green")

    _, queue = http_call(base_url, "GET", "/queue")
    assert queue["active_count"] == 0, "queue should be empty after landing"
    print(">> OK: failed head returned; follower rebuilt, retested and landed.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--repo", type=Path, default=Path("./sample-repo"))
    parser.add_argument(
        "--scenario", choices=["happy", "rebuild", "all"], default="all"
    )
    args = parser.parse_args()

    wait_for_health(args.base_url)
    if args.scenario in ("happy", "all"):
        scenario_happy(args.base_url, args.repo.resolve())
    if args.scenario in ("rebuild", "all"):
        scenario_rebuild(args.base_url, args.repo.resolve())
    print("\nDEMO COMPLETED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
