"""Mergeability through the operator entry point, with a real local Git server."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

import pipeline
import publication
import tick
from conftest import publication_remote, seed_managed_pr
from test_discussion_context import source
from test_fixer_reports import revision_for, review_at
from test_review_reports import (
    comment, install_reviewer_shim, report, report_repo, wait_for_artifact, wait_for_engine_result,
)
from test_smoke_loop import loop_repo, run_until_reported_stop


@pytest.fixture
def branches(report_repo, report):
    root, env = report_repo

    def git(*args):
        return subprocess.check_output([env["LOOP_TEST_GIT"], *args], cwd=root,
                                       text=True, stderr=subprocess.PIPE).strip()

    def commit(contents):
        (root / "worker").write_text(contents)
        git("add", "worker")
        git("commit", "-m", "process supervision")
        return git("rev-parse", "HEAD")

    commit("stop()\n")
    publication_remote(root, env, fix=True)
    git("switch", "-c", "fix")
    (root / "unrelated").write_text("keep\n")
    git("add", "unrelated")
    head = commit("wait(launcher_pid)\n")
    git("push", env["LOOP_TEST_REMOTE"], "fix")
    git("switch", "main")
    env["LOOP_TEST_SHA"] = head
    env["LOOP_TEST_BASE"] = git("rev-parse", "HEAD")
    seed_managed_pr(root, "example/loop", 7, head)
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    env["LOOP_TEST_FETCH_REMOTE"] = "1"
    template = revision_for(pipeline.review_reports.handoff(review_at(report, head, head)))
    (bin_dir / "claude").write_text(f"#!{sys.executable}\nreport = {template!r}\n" + RESOLVER)
    install_reviewer_shim(root, env, dict(report, verdict="ready_for_human", findings=[]))
    (root / "label").write_text("ai:implemented")

    def advance(conflict=True):
        if conflict:
            commit("assert process_group_dead()\n")
        else:
            git("commit", "--allow-empty", "-m", "advance base")
        git("push", env["LOOP_TEST_REMOTE"], "main")
        env["LOOP_TEST_BASE"] = git("rev-parse", "HEAD")
        return env["LOOP_TEST_BASE"]

    return root, env, git, advance


def test_stopped_review_reopens_once_for_conflicting_base(branches):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    assert "stop=true" in run_until_reported_stop(root, env, ["--loop", "pr:7"])
    assert label(root) == "ai:ready-for-human"
    original, = reports(root)
    base = advance()
    result = run_tick(root, env)
    assert label(root) == "ai:fixing", result.stderr
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    assert marker["base_sha"] == base
    assert "tree" not in marker["publication"]
    assert marker["review_handoff"]["conflict"]["paths"] == ["worker"]
    assert original in (work / "prompt.txt").read_text()
    assert not (root / "pushes.jsonl").exists()
    (root / "interrupt-push").touch()
    assert run_tick(root, env, "pr:7", check=False).returncode < 0
    (root / "interrupt-push").unlink()
    # GitHub accepts the comment but its response never reaches the controller.
    run_tick(root, dict(env, LOSE_RESPONSE="1"), "pr:7")
    assert len(reports(root)) == 2 and label(root) == "ai:fixing"
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:reviewing"
    wait_for_artifact(work / "completion.json")
    candidate = (root / "published-head").read_text()
    assert git("log", "-1", "--format=%P", candidate) == base
    assert git("show", candidate + ":worker") == "wait(launcher_pid)\nassert process_group_dead()"
    assert git("show", candidate + ":unrelated") == "keep"
    pushes = (root / "pushes.jsonl").read_text().splitlines()
    assert len(pushes) == 1 and "--force-with-lease=refs/heads/fix:" + env["LOOP_TEST_SHA"] in pushes[0]
    assert "stop=true" in run_until_reported_stop(root, env, ["--loop", "--only", "pr:7"])
    assert label(root) == "ai:ready-for-human"
    assert (root / "launches").read_text() == "fix\n"
    history = reports(root)
    assert history[0] == original and candidate in history[-1]
    assert len(history) == 3 and "worker" in history[1]
    assert pipeline.count_review_rounds([comment(s) for s in history], trusted_author="test-owner") == 2


@pytest.mark.parametrize("finding", [False, True])
def test_conflict_at_review_preserves_verdict_and_all_findings(branches, report, finding):
    root, env, git, advance = branches
    base = advance()
    if finding:
        install_reviewer_shim(root, env, report)
    run_tick(root, env, "pr:7")
    work = root / ".claude/worktrees/pr-7"
    wait_for_artifact(work / "completion.json")
    result = run_tick(root, env, "pr:7")
    assert label(root) == "ai:fixing", result.stderr
    wait_for_engine_result(work)
    original, = reports(root)
    assert ("changes_requested" if finding else "ready_for_human") in original
    marker = json.loads((work / "dispatch.json").read_text())
    refs = marker["review_handoff"]["finding_refs"]
    assert any(ref.endswith(":F1") for ref in refs) == finding
    assert len(refs) == 1 + finding
    assert base in (work / "prompt.txt").read_text()
    assert "ai:ready-for-human" not in workflow_edits(root)
    assert "stop=false" in result.stderr


def test_ready_pair_cache_and_scope_do_not_hide_failed_refresh(branches):
    root, env, git, advance = branches
    run_tick(root, env, "pr:7")
    wait_for_artifact(root / ".claude/worktrees/pr-7/completion.json")
    run_tick(root, env, "pr:7")
    original = reports(root)
    edits = workflow_edits(root)
    new_base = advance(False)
    assert "stop=true" in run_tick(root, env, "--only", "pr:7").stderr
    assert git("rev-parse", "origin/main") == new_base
    counter = root / ".claude/worktrees/.tick-state/quiescent-counters/queue.txt"
    counter.write_text("2")
    assert "stop=true" in run_until_reported_stop(root, env, ["--loop"])
    advance()
    (root / "target-items.json").write_text(json.dumps({
        "pr:9": {"number": 9, "state": "CLOSED", "labels": []},
        "issue:8": {"number": 8, "state": "OPEN", "labels": [], "closedByPullRequestsReferences": [{
            "number": 7, "id": "PR_7", "url": "https://github.com/example/loop/pull/7",
            "repository": {"name": "loop", "owner": {"login": "example"}},
        }]},
    }))
    assert "stop=true" in run_tick(root, env, "--only", "pr:9").stderr
    assert git("rev-parse", "origin/main") == new_base
    assert "stop=false" in run_tick(root, dict(env, FAIL_FETCH="main"), "pr:7").stderr
    assert label(root) == "ai:ready-for-human"
    assert reports(root) == original and workflow_edits(root) == edits
    assert not (root / "launches").exists()
    assert "stop=false" in run_tick(root, env, "#8").stderr
    assert label(root) == "ai:fixing"
    wait_for_engine_result(root / ".claude/worktrees/pr-7")


@pytest.mark.parametrize("case", ["ambiguous", "unmerged", "failed", "no-change", "omitted", "stale", "revoked", "held", "removed", "markers"])
def test_conflict_requires_verified_resolution_and_live_authority(branches, report, case):
    root, env, git, advance = branches
    base = advance()
    review = review_at(report, base, env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([review]))
    (root / "label").write_text("ai:changes-requested")
    env["RESOLUTION"] = case
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:fixing"
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    if case == "removed":
        (root / "reports.json").write_text("[]")
    if case == "revoked":
        (root / "protected").touch()
    if case == "held":
        (root / "label").write_text("ai:needs-human-decision")
    run_tick(root, env, "pr:7")
    assert not (root / "pushes.jsonl").exists()
    assert label(root) == "ai:needs-human-decision"
    assert list((root / ".claude/worktrees/.harvest-evidence").glob("pr-7-*/result.json"))


@pytest.mark.parametrize("reason", ["wrong-head", "limit", "missing-review", "fetch", "hold"])
def test_conflict_cannot_bypass_fixer_admission(branches, report, reason):
    root, env, git, advance = branches
    head = env["LOOP_TEST_SHA"]
    old_base = git("rev-parse", "HEAD")
    advance()
    report.update(verdict="ready_for_human", findings=[])
    original = review_at(report, old_base, old_base if reason == "wrong-head" else head, "main")
    (root / "reports.json").write_text(json.dumps([] if reason == "missing-review" else [original]))
    (root / "label").write_text("ai:ready-for-human")
    if reason == "hold":
        (root / "label").write_text("ai:ready-for-human\nai:needs-human-decision")
    elif reason == "limit":
        with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
            config.write("max_iterations=1\n")
    elif reason == "fetch":
        env["FAIL_FETCH"] = "fix"
    run_tick(root, env, "--only", "pr:7")
    if reason == "hold":
        assert not workflow_edits(root) and reports(root) == [original]
    else:
        expected = "ai:max-iterations" if reason == "limit" else "ai:needs-human-decision"
        assert label(root) == expected
    assert not (root / "launches").exists() and not (root / "pushes.jsonl").exists()


@pytest.mark.parametrize("reply", ["", "Also check the timeout.", pipeline.REVIEW_MARKER + "\nCheck the timeout."])
def test_recheck_keeps_controller_resolution_references(branches, report, reply):
    root, env, git, advance = branches
    base = advance()
    original = review_at(report, base, env["LOOP_TEST_SHA"], "main")
    history = [original, reply] if reply else [original]
    (root / "reports.json").write_text(json.dumps(history))
    (root / "label").write_text("ai:changes-requested")
    run_tick(root, env, "pr:7")
    work = root / ".claude/worktrees/pr-7"
    assert label(root) == "ai:fixing"
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    refs = marker["review_handoff"]["finding_refs"]
    assert any(ref.endswith(":F1") for ref in refs)
    assert any(ref.endswith(":C1") for ref in refs) == bool(reply)
    assert original in (work / "prompt.txt").read_text()
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    argv = json.loads((root / "reviewer-argv.json").read_text())
    prompt = next(arg for arg in argv if "Review PR #7" in arg)
    snapshot = prompt.split("Controller finding snapshot for that exact report:\n", 1)[1].splitlines()[0]
    assert json.loads(snapshot) == marker["review_handoff"]


@pytest.mark.parametrize("kind,change", [
    ("comments", "delete"), ("comments", "edit"), ("comments", "replace"), ("comments", "unchanged"),
    ("reviews", "dismiss"), ("reviews", "revoke"), ("reviews", "unreadable"),
    ("reviews", "unchanged"),
])
def test_conflict_publication_rechecks_approved_input(branches, report, kind, change):
    root, env, git, advance = branches
    base = advance()
    original = review_at(report, base, env["LOOP_TEST_SHA"], "main")
    (root / "label").write_text("ai:changes-requested")
    config = Path(env["PR_PIPELINE_CONFIG"])
    settings = config.read_text()
    config.write_text(settings + 'approved_reviewers=["alice"]\n')
    request = dict(source("A", body="Include the timeout."), author={"login": "alice"},
                   createdAt="2026-01-02T00:00:00Z")
    history = [original]
    pages = {"reviews": [[]]}
    if kind == "reviews":
        request.update(state="CHANGES_REQUESTED", submittedAt=request["createdAt"], commit=None)
        pages["reviews"][0].append(request)
    else:
        history.append(request)
    (root / "reports.json").write_text(json.dumps(history))
    context = root / "context.json"
    data = {"pr": {"body": "PR", "closingIssuesReferences": []}, "issues": {},
            "discussion": {"PR": pages}}
    context.write_text(json.dumps(data))
    run_tick(root, env, "pr:7")
    work = root / ".claude/worktrees/pr-7"
    assert label(root) == "ai:fixing"
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    assert marker["approved_input_sha256"] == pipeline.approved_input_identity(request)
    if change == "delete":
        history.pop()
    elif change == "edit":
        request.update(body="Different request", editor=request["author"],
                       lastEditedAt="2026-01-03T00:00:00Z", includesCreatedEdit=True)
    elif change == "replace":
        request["id"] = "B"
    elif change == "dismiss":
        request["state"] = "DISMISSED"
    elif change == "revoke":
        config.write_text(settings)
    elif change == "unreadable":
        context.write_text(json.dumps({**data, "after_discussion": {"reviews": [{}]}}))
        run_tick(root, env, "pr:7")
        assert not (root / "pushes.jsonl").exists()
        assert label(root) == "ai:fixing" and (work / "result.json").exists()
    (root / "reports.json").write_text(json.dumps(history))
    context.write_text(json.dumps(data))
    run_tick(root, env, "pr:7")
    if change in ("unchanged", "unreadable"):
        assert label(root) == "ai:reviewing"
        wait_for_artifact(work / "completion.json")
        assert len((root / "pushes.jsonl").read_text().splitlines()) == 1
    else:
        assert not (root / "pushes.jsonl").exists()
        assert label(root) == "ai:needs-human-decision"
    assert (root / "launches").read_text() == "fix\n"
    assert not pipeline.valid_marker({k: v for k, v in marker.items() if k != "approved_input_sha256"})


@pytest.mark.parametrize("args", [("pr:7",), ("--only", "pr:7"), ()])
@pytest.mark.parametrize("failure", ["fail-comment", "fail-label"])
def test_ready_conflict_retries_failed_escalation(branches, args, failure):
    root, env, git, advance = branches
    advance()
    (root / "label").write_text("ai:ready-for-human")
    counter = root / ".claude/worktrees/.tick-state/quiescent-counters/queue.txt"
    counter.parent.mkdir(parents=True, exist_ok=True)
    counter.write_text("2")
    (root / failure).touch()
    first = run_tick(root, env, *args)
    assert label(root) == "ai:ready-for-human"
    assert "stop=false" in first.stderr
    if not args:
        assert counter.read_text().strip() == "0"
    (root / failure).unlink()
    second = run_tick(root, env, *args)
    assert label(root) == "ai:needs-human-decision"
    assert len(reports(root)) == 1 and not (root / "launches").exists()
    if args:
        assert "stop=true" in second.stderr


@pytest.mark.parametrize("args", [("pr:7",), ("--only", "pr:7")])
@pytest.mark.parametrize("field,value", [
    ("headRefOid", "b" * 40), ("baseRefName", "release"), ("baseRefOid", "c" * 40),
])
def test_settlement_requires_the_checked_ready_pair(branches, args, field, value):
    root, env, git, advance = branches
    (root / "label").write_text("ai:ready-for-human")
    changed = dict(env, LOOP_TEST_OBSERVATION=json.dumps({field: value}))
    assert "stop=false" in run_tick(root, changed, *args).stderr
    assert "stop=true" in run_tick(root, env, *args).stderr
    assert not workflow_edits(root) and not (root / "launches").exists()


def test_new_closing_pr_needs_its_own_merge_check(branches):
    root, env, git, advance = branches
    (root / "label").write_text("ai:ready-for-human")
    (root / "target-items.json").write_text(json.dumps({
        "issue:8": {"number": 8, "state": "OPEN", "labels": [], "closedByPullRequestsReferences": [{
            "number": 7, "id": "PR_7", "url": "https://github.com/example/loop/pull/7",
            "repository": {"name": "loop", "owner": {"login": "example"}},
        }]},
    }))
    (root / "hide-closing-once").touch()
    assert "stop=false" in run_tick(root, env, "#8").stderr
    cache = root / ".claude/worktrees/.tick-state/mergeability/pr-7.json"
    assert not cache.exists()
    assert "stop=true" in run_tick(root, env, "#8").stderr
    assert json.loads(cache.read_text())["head_sha"] == env["LOOP_TEST_SHA"]
    assert not workflow_edits(root)


@pytest.mark.parametrize("initial_conflict,approved", [(True, False), (False, False), (False, True)])
def test_interrupted_conflict_pickup_retries_the_same_review(branches, report, initial_conflict, approved):
    root, env, git, advance = branches
    base = advance(initial_conflict)
    original = review_at(report, base, env["LOOP_TEST_SHA"], "main")
    history = [original, "Also check the timeout."] if approved else [original]
    (root / "reports.json").write_text(json.dumps(history))
    (root / "label").write_text("ai:changes-requested")
    # Fail prompt creation after the controller pins the receipt but before
    # any process launches. The real pre-launch cleanup removes the scratch.
    run_tick(root, dict(env, BLOCK_PROMPT="1"), "pr:7")
    work = root / ".claude/worktrees/pr-7"
    assert not (work / "dispatch.json").exists()
    receipt = work.parent / ".tick-state/publication/fix-7.json"
    record = json.loads(receipt.read_text())
    assert ("index" in record["dispatch"]["publication"]) == initial_conflict
    assert label(root) == "ai:changes-requested"
    if not initial_conflict:
        advance()
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:fixing"
    wait_for_engine_result(work)
    assert reports(root) == history and not (root / "pushes.jsonl").exists()
    assert (root / "launches").read_text() == "fix\n"
    retry = json.loads(receipt.read_text())
    assert retry["status"] == "pending" and "index" in retry["dispatch"]["publication"]
    assert retry["dispatch"]["review_sha256"] == record["dispatch"]["review_sha256"]
    assert record["status"] == "unstarted"
    assert record["pipeline_review_sha256"] == pipeline.review_reports.digest(original)


@pytest.mark.parametrize("status", ["pending", "prepared", "published", "malformed", "different-review",
                                    "wrong-base", "wrong-head", "wrong-source"])
def test_conflict_retry_requires_proof_the_fixer_never_started(tmp_path, monkeypatch, report, status):
    head, base = "a" * 40, "b" * 40
    original = review_at(report, base, head, "main")
    handoff = pipeline.review_reports.handoff(original)
    conflict = dict(head_sha=head, base_ref="main", base_sha=base, paths=["worker"],
                    review_sha256=handoff["comment_sha256"])
    marker = dict(engine="claude", stage="fix", pr_number=7, deadline=9999999999,
                  base_ref="main", base_sha=base, head_sha=head, dispatch_id="fix-7-publish-test",
                  pre_label=pipeline.LABEL_CHANGES_REQUESTED, report_protocol_version=2,
                  review_sha256=handoff["comment_sha256"],
                  review_handoff=pipeline.review_reports.with_conflict(handoff, conflict),
                  publication=dict(branch="fix", index="c" * 40, repo="example/loop", remote="origin"))
    assert pipeline.valid_marker(dict(marker, state="launching"))
    monkeypatch.setattr(tick, "WT_ROOT", str(tmp_path))
    monkeypatch.setattr(tick, "TRUSTED_REVIEW_AUTHOR", "test-owner")
    record = dict(dispatch=marker, status=status, candidate="")
    if status in ("prepared", "published"):
        record["candidate"] = "d" * 40
    if status not in ("pending", "prepared", "published"):
        record.update(status="unstarted", pipeline_review_sha256=handoff["comment_sha256"])
    if status == "malformed":
        record["candidate"] = "d" * 40
    if status == "different-review":
        original = review_at(dict(report, reasoning="New review"), base, head, "main")
    if status == "wrong-base":
        marker["base_ref"] = conflict["base_ref"] = "release"
    if status == "wrong-head":
        marker["head_sha"] = conflict["head_sha"] = "e" * 40
    comments = [comment(original)]
    if status == "wrong-source":
        comments.append(dict(comment("Additional finding."), id="new"))
    publication.write(publication.dispatch_path(str(tmp_path), marker), record)
    with pytest.raises(publication.Refused):
        tick._current_review(7, comments, head, "main", ())


def test_cached_merge_requires_the_exact_pair_and_typed_identity(tmp_path, monkeypatch):
    head, base = "a" * 40, "b" * 40
    probes = []
    monkeypatch.setattr(tick, "_merge_paths", lambda *args: probes.append(args) or [])

    def check(number=1, ref="main", tip=base, oid=head):
        return tick._check_merge(str(tmp_path), ".", number, ref, tip, oid, None, phase="dispatch")

    check()
    check()
    assert len(probes) == 1
    path = tmp_path / ".tick-state/mergeability/pr-1.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "pr": True}))
    check()
    check(ref="release")
    check(ref="release", tip="d" * 40)
    check(ref="release", tip="d" * 40, oid="e" * 40)
    check(2)
    assert len(probes) == 6


# --- Helpers ---


def workflow_edits(root):
    calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
    return [args[args.index("--add-label") + 1] for args in calls if "--add-label" in args]


def label(root):
    return (root / "label").read_text()


def reports(root):
    return json.loads((root / "reports.json").read_text())


def run_tick(root, env, *args, check=True):
    script = Path(__file__).parents[1] / "tick.sh"
    result = subprocess.run(["bash", str(script), *args], cwd=root, env=env, text=True,
                            capture_output=True, timeout=60)
    if check:
        assert result.returncode == 0, result.stderr
        assert not (root / "unexpected").exists(), (root / "unexpected").read_text()
    return result


RESOLVER = r'''
import json, os, subprocess, sys
from pathlib import Path
root = Path(os.environ["LOOP_TEST_ROOT"])
with (root / "launches").open("a") as log:
    log.write("fix\n")
prompt = sys.stdin.read()
marker = json.loads(Path("dispatch.json").read_text())
git = os.environ["LOOP_TEST_GIT"]
index = Path(subprocess.check_output([git, "rev-parse", "--git-path", "index"], text=True).strip())
unmerged = index.read_bytes()
entries = subprocess.check_output([git, "ls-files", "--stage", "-z"])
digest = subprocess.check_output([git, "hash-object", "--stdin"], input=entries).decode().strip()
assert digest == marker["publication"]["index"] and digest in prompt
assert subprocess.check_output([git, "ls-files", "-u"]).count(b"worker") == 3
assert Path("unrelated").read_text() == "keep\n"
assert "wait(launcher_pid)" in Path("worker").read_text()
assert "assert process_group_dead()" in Path("worker").read_text()
report.update(dispatch_id=marker["dispatch_id"], pinned_head=marker["head_sha"],
              review_sha256=marker["review_sha256"], additional_context="")
report["findings"] = [dict(report["findings"][0], reference=ref, change="worker retains wait and assertion")
                      for ref in marker["review_handoff"]["finding_refs"]]
case = os.environ.get("RESOLUTION")
if case in ("ambiguous", "no-change"):
    report["published_head"] = marker["head_sha"]
    report["outcome"] = "NEEDS_HUMAN_DECISION" if case == "ambiguous" else "NO_CHANGES_RECHECK_NEEDED"
    for finding in report["findings"]:
        finding["disposition"] = "unresolved" if case == "ambiguous" else "no-change"
else:
    if case != "markers":
        Path("worker").write_text("wait(launcher_pid)\nassert process_group_dead()\n")
    subprocess.run([git, "add", "worker"], check=True)
    subprocess.run([git, "commit", "-qm", "fix: supervise\n\nWhat:\nWait\n\nWhy:\nCleanup"], check=True)
    report["published_head"] = subprocess.check_output([git, "rev-parse", "HEAD"], text=True).strip()
if case == "unmerged":
    index.write_bytes(unmerged)
    assert subprocess.check_output([git, "ls-files", "-u"])
if case == "failed":
    report["verification_status"] = "failed"
if case == "omitted":
    report["findings"].pop()
if case == "stale":
    report["dispatch_id"] = "earlier-dispatch"
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "result": json.dumps(report), "structured_output": report}))
'''
