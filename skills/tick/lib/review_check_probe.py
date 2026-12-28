"""Prove the operator's readiness command, then one isolated request and reply.

Preflight runs this only when the target repository opted in. The readiness
command runs in a copy of the target's current commit. The request goes through
the reviewer's own launch settings, as one paid call against a synthetic
repository with the operator's image and limits.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time

import pipeline
import review_check
import review_check_runner
import tick

# Exit 1 is the expected difference between the revisions. A broken isolation
# rule exits 3, which the runner reports as inconclusive.
CHECK = """fail() { echo "isolation: $1"; exit 3; }
test ! -e "$(cat canary-path)" || fail "host file is readable"
test ! -e /var/run/docker.sock || fail "container runtime socket is present"
(: > /etc/review-check) 2>/dev/null && fail "image filesystem is writable"
for entry in /sys/class/net/*; do
  test "${entry##*/}" = lo || fail "network interface ${entry##*/} is present"
done
test -f base-only
"""
PROMPT = """This synthetic repository tests your tool access. Call run_check once with
command_id preflight. Expect head failed and base passed. Then return a protocol 2
report with verdict ready_for_human, no findings, and the exact environment_sha256
value from the reply in verification. If the call fails, return needs_human_decision."""


def configured_policy() -> tuple[str, review_check.Policy | None]:
    target = pipeline.resolve_target()
    config = pipeline.resolve_config(target.repo)
    problems = [w for w in config.warnings if "review_check" in w]
    if problems:
        raise RuntimeError("; ".join(problems))
    return target.repo, config.review_check


def prove_ready(repo: str, policy: review_check.Policy, docker: str, host: str, root: Path) -> None:
    """Run ``ready`` on the current commit, as each check does on both of its copies."""
    head = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
                          timeout=20).stdout.strip()
    marker = {"dispatch_id": "preflight-" + secrets.token_hex(8), "pr_number": 0, "base_sha": head,
              "head_sha": head, "deadline": time.time() + 900}
    job = review_check.make_job(policy, marker=marker, repo=repo, worktree=os.getcwd(), docker=docker, host=host)
    runner = review_check_runner.Runner(job, root)
    runner.start_clock()
    problem = output = ""
    try:
        with runner.source(head, None) as archive:
            runner.require_ready("head", archive)
    except (review_check_runner.Inconclusive, review_check_runner.Unsafe) as exc:
        problem, output = str(exc), review_check_runner.excerpt(getattr(exc, "output", b""))
    problem = review_check.sweep(runner.docker_client, [review_check.digest(job)]) or problem
    if problem:
        raise RuntimeError(f"ready: {problem}" + ("\n" + output if output else ""))


def probe(binary: str, repo: str, policy: review_check.Policy, root: Path) -> str:
    docker, host = review_check.runtime(policy.image)
    prove_ready(repo, policy, docker, host, root)
    checkout, home, directory = root / "repo", root / "home", root / "check"
    for path in (checkout, home / "tmp", home / ".codex", directory):
        path.mkdir(parents=True)
    auth = Path(tick._operator_codex_home()) / "auth.json"
    if not auth.is_file():
        raise RuntimeError("Missing Codex login. Run codex login first.")
    (home / ".codex/auth.json").symlink_to(auth.resolve())
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(home / "tmp"),
           "CODEX_HOME": str(home / ".codex"), "GIT_TERMINAL_PROMPT": "0"}

    def git(*args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=preflight", "-c", "user.email=preflight@localhost", *args],
                              cwd=checkout, env=env, check=True, capture_output=True, text=True,
                              timeout=20).stdout.strip()

    canary = root / "canary"
    canary.write_text(secrets.token_hex(16))
    (checkout / "check.sh").write_text(CHECK)
    (checkout / "canary-path").write_text(str(canary))
    (checkout / "base-only").touch()
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    git("rm", "-q", "base-only")
    git("commit", "-qm", "head")
    marker = {"dispatch_id": "preflight-" + secrets.token_hex(8), "pr_number": 0, "base_sha": base,
              "head_sha": git("rev-parse", "HEAD"), "deadline": time.time() + 900}
    # The synthetic repository has no project to load. prove_ready covered that command.
    policy = policy._replace(commands={"preflight": ("/bin/sh", "check.sh")}, test_path="", fail_exits=(1,),
                             ready=("/bin/sh", "-c", "exit 0"))
    job = review_check.make_job(policy, marker=marker, repo=repo, worktree=str(checkout), docker=docker, host=host)
    marker[review_check.MARKER_PIN] = review_check.digest(job)
    (directory / review_check.JOB).write_text(json.dumps(job))

    config = pipeline.resolve_config(repo)
    model, effort = tick.resolve_reviewer_model_settings(
        model_override=config.review_model, effort_override=config.review_effort)
    output = root / "review.json"
    started = time.monotonic()
    try:
        result = subprocess.run(
            [binary, "exec", "--json", "--output-schema",
             str(Path(__file__).resolve().parents[1] / "review-schema.json"), "-s", "read-only", "--ephemeral",
             "--ignore-user-config", "--ignore-rules", *review_check.launch_flags(job, directory),
             "--model", model, "-c", f'model_reasoning_effort="{effort}"', "-o", str(output),
             review_check.guidance(job) + "\n\n" + PROMPT],
            cwd=checkout, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=policy.seconds + 180)
    finally:
        settled = review_check.settle(directory, marker, repo)  # Also stops an unfinished check.
    if not settled.clean:
        raise RuntimeError(settled.reason)
    if result.returncode:
        raise RuntimeError(f"codex exec ended with exit status {result.returncode}. " + result.stderr[-500:])
    if settled.status in ("off", "unused"):
        raise RuntimeError("The request did not reach the runner. This Codex build may not allow the tool.")
    observed = settled.record["result"] if settled.record else {}
    if settled.status != "observed" or not observed["matches_expectation"]:
        raise RuntimeError(f"The check was {settled.status}. {settled.reason}")
    report = pipeline.review_reports.loads(output.read_text(encoding="utf-8"))
    if (pipeline.review_reports.validation_problem(report)
            or observed["environment_sha256"] not in report["verification"]):
        raise RuntimeError("The reply did not reach the reviewer's report.")
    return (f"one isolated check on two revisions in {observed['seconds']}s, "
            f"{time.monotonic() - started:.0f}s for the review call")


def main(binary: str) -> int:
    try:
        repo, policy = configured_policy()
    except ValueError as exc:
        print(f"SKIP(d): review check not tested outside a target checkout: {exc}")
        return 0
    except RuntimeError as exc:
        print(f"FAIL(d): {exc}")
        return 1
    if policy is None:
        return 0
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
            print("PASS(d): " + probe(binary, repo, policy, Path(work)))
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"FAIL(d): {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
