"""Mergeability through the operator entry point, with a real local Git server."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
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
from test_smoke_loop import loop_repo, run_until_reported_stop, scope_item, scope_pr, tick_entries, tick_log_text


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
    template = current_revision(pipeline.review_reports.handoff(review_at(report, head, head)))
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


def test_clean_target_advances_keep_one_review(branches):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    original = env["LOOP_TEST_BASE"]
    run_tick(root, env, "pr:7")
    (root / "independent").write_text("another change\n")
    git("add", "independent")
    advance(False)
    advance(False)
    tip = advance(False)
    wait_for_artifact(work / "completion.json")
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:ready-for-human"
    body, = reports(root)
    assert f"base tip `{original}`" in body and env["LOOP_TEST_SHA"] in body
    cache = work.parent / ".tick-state/mergeability/pr-7.json"
    assert json.loads(cache.read_text())["base_sha"] == tip
    later = advance(False)
    assert "stop=true" in run_tick(root, env, "--only", "pr:7").stderr
    assert json.loads(cache.read_text())["base_sha"] == later
    assert [e["stage"] for e in tick_entries(root) if e["action"] == "launch"] == ["review"]
    assert workflow_edits(root) == ["ai:reviewing", "ai:ready-for-human"]
    assert reports(root) == [body] and not (root / "launches").exists()


@pytest.mark.parametrize("finding,pickup", [
    (False, ""), (True, ""), (False, "ai:implemented"), (True, "ai:revised"),
])
def test_review_retries_unknown_merge_and_lost_post_across_advances(branches, report, finding, pickup):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    if pickup:
        (root / "label").write_text(pickup)
    if finding:
        install_reviewer_shim(root, env, report)
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    marker = (work / "dispatch.json").read_bytes()
    if pickup:
        # Simulate interruption between marker publication and the pickup edit.
        assert json.loads(marker)["pre_label"] == pickup
        (root / "label").write_text(pickup)
    if not finding:
        advance(False)
    shim = Path(env["PATH"].split(os.pathsep)[0]) / "git"
    script = shim.read_text()
    shim.write_text(script.replace('case "$arg" in', 'case "$arg" in\n        merge-tree) exit 1 ;;'))
    run_tick(root, env, "pr:7")
    assert reports(root) == [] and workflow_edits(root) == ["ai:reviewing"]
    assert (work / "dispatch.json").read_bytes() == marker
    shim.write_text(script)
    run_tick(root, dict(env, LOSE_RESPONSE="1"), "pr:7")
    original, = reports(root)
    assert label(root) == (pickup or "ai:reviewing") and (work / "dispatch.json").read_bytes() == marker
    assert [e["stage"] for e in tick_entries(root) if e["action"] == "launch"] == ["review"]
    assert ("changes_requested" if finding else "ready_for_human") in original
    advance(False)
    if finding and not pickup:
        # A failed pickup edit leaves review custody at the marker's pre-label.
        (root / "label").write_text("ai:implemented")
    if pickup and not finding:
        run_tick(root, env, "pr:7")
    else:
        harvest_without_dispatch(root, env)
    expected = "ai:changes-requested" if finding else "ai:ready-for-human"
    assert workflow_edits(root) == ["ai:reviewing", expected]
    assert reports(root) == [original] and not (work / "dispatch.json").exists()
    archive = work.parent / ".harvest-evidence" / ("pr-7-" + json.loads(marker)["dispatch_id"])
    assert (archive / "review-rendered.md").read_text() == original
    handoff, = [e for e in tick_entries(root) if e["action"] == "review_handoff"]
    assert handoff["details"]["rounds"] == 1


@pytest.mark.parametrize("failure,owner", [
    (False, "ai:fixing"), (False, "ai:fixing\nai:changes-requested"),
    (True, "ai:fixing"), (True, "ai:reviewing\nai:fixing"), (True, "ai:reviewing"),
])
def test_reviewer_reconciliation_respects_transfer(branches, failure, owner):
    root, env, _, _ = branches
    work = root / ".claude/worktrees/pr-7"
    if failure:
        codex = Path(env["PATH"].split(os.pathsep)[0]) / "codex"
        codex.write_text(codex.read_text().split("schema = json.loads")[0] + "sys.exit(1)\n")
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    if failure:
        assert json.loads((work / "completion.json").read_text())["exit_status"] == 1
        # Transfer after reconciliation has classified a wrapper failure.
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        hook = 'label = (root / "label").read_text()'
        gh.write_text(gh.read_text().replace(hook, f'''
if not (root / "archived").exists() and any((work.parent / ".harvest-evidence").glob("pr-7-*/completion.json")):
    (root / "label").write_text({owner!r})
    (root / "archived").touch()
''' + hook))
    else:
        (root / "label").write_text(owner)
    harvest_without_dispatch(root, env)
    assert not failure or (root / "archived").exists()
    authorized = owner == "ai:reviewing"
    assert workflow_edits(root) == ["ai:reviewing"] + ["ai:needs-human-decision"] * authorized
    assert reports(root) == []
    assert label(root) == ("ai:needs-human-decision" if authorized else owner)
    if not failure or authorized:
        assert not (work / "dispatch.json").exists()
    else:
        assert (work / "completion.json").exists()


@pytest.mark.parametrize("outcome,when,change", [
    ("human", "history", "transfer"), ("human", "posted", "transfer"),
    ("invalid", "history", "closed"), ("invalid", "posted", "head"),
    ("human", "history", "retarget"), ("human", "posted", "unknown"),
    ("invalid", "history", "hold"),
] + [(outcome, when, change) for outcome in ("ready", "changes") for when, change in [
    ("initial", "malformed"),
    ("history", "head"), ("history", "closed"), ("history", "transfer"),
    ("posted", "head"), ("posted", "retarget"), ("posted", "closed"),
    ("posted", "hold"), ("posted", "transfer"), ("posted", "unknown"),
]])
def test_review_publication_rechecks_authority(branches, report, outcome, when, change):
    root, env, _, _ = branches
    if outcome == "human":
        report.update(verdict="needs_human_decision", findings=[])
    elif outcome == "invalid":
        report.update(findings=[])
    if outcome != "ready":
        install_reviewer_shim(root, env, report)
        if outcome == "changes" and change == "hold":
            with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
                config.write("max_iterations=1\n")
    run_tick(root, env, "pr:7")
    work = root / ".claude/worktrees/pr-7"
    wait_for_artifact(work / "completion.json")
    marker = (work / "dispatch.json").read_bytes()
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    # Change the PR during history pagination or between publication and relabel.
    hook = 'if (root / "live-body").exists():'
    gh.write_text(gh.read_text().replace(hook, f'''
changed = root / "changed"
history = "--slurp" in a and any("comments(first:" in arg for arg in a)
if {when!r} == "initial" or (history if {when!r} == "history" else reports):
    changed.touch()
if changed.exists():
    change = {change!r}
    if change in ("transfer", "hold"):
        owner = "ai:fixing" if change == "transfer" else "ai:needs-human-decision"
        (root / "label").write_text(owner)
        item["labels"] = [dict(name=owner)]
    elif change == "closed":
        item["state"] = "CLOSED"
    elif change == "retarget":
        item["baseRefName"] = "release"
    elif change == "malformed":
        item["headRefOid"] = "unavailable"
    else:
        item["headRefOid"] = "d" * 40 if change == "head" else None
''' + hook))
    run_tick(root, env, "pr:7")
    assert (root / "changed").exists()
    assert len(reports(root)) == int(when == "posted")
    assert workflow_edits(root) == ["ai:reviewing"]
    assert (work / "dispatch.json").read_bytes() == marker
    assert (work / "review.json").exists()


@pytest.mark.parametrize("retry", ["transfer", "cap-transfer", "head", "lost", "pre-label"])
def test_review_escalation_rechecks_pending_intent(branches, report, retry):
    root, env, _, advance = branches
    install_reviewer_shim(root, env, dict(report, verdict="needs_human_decision", findings=[]))
    run_tick(root, env, "pr:7")
    work = root / ".claude/worktrees/pr-7"
    wait_for_artifact(work / "completion.json")
    intent = Path(tick._terminal_intent_path(str(work.parent), "pr", 7))
    if retry == "lost":
        run_tick(root, dict(env, LOSE_RESPONSE="1"), "pr:7")
    elif retry == "cap-transfer":
        (work.parent / "7-attempts").write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS))
        (root / "fail-comment").touch()
        (root / "fail-label").touch()
        run_tick(root, env, "pr:7")
        (root / "fail-comment").unlink()
        (root / "fail-label").unlink()
        assert json.loads(intent.read_text())["kind"] == "cap"
    else:
        failure = root / ("fail-label" if retry == "head" else "fail-comment")
        failure.touch()
        run_tick(root, env, "pr:7")
        failure.unlink()
    assert intent.exists() and label(root) == "ai:reviewing"
    prior = reports(root)
    assert len(prior) == int(retry in ("head", "lost"))
    advance(False)
    if retry == "lost":
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        script = gh.read_text()
        gh.write_text(script.replace('if (root / "live-body").exists():', '''
if "--slurp" in a and any("comments(first:" in arg for arg in a):
    sys.exit(1)
if (root / "live-body").exists():'''))
        harvest_without_dispatch(root, env)
        assert intent.exists() and label(root) == "ai:reviewing" and reports(root) == prior
        gh.write_text(script)
    if retry.endswith("transfer"):
        (root / "label").write_text("ai:fixing")
    if retry == "head":
        (root / "published-head").write_text("a" * 40)
    if retry == "pre-label":
        (root / "label").write_text("ai:implemented")
    harvest_without_dispatch(root, env)
    if retry == "head" or retry.endswith("transfer"):
        assert reports(root) == prior
        assert label(root) == ("ai:implemented" if retry == "head" else "ai:fixing")
    else:
        assert len(reports(root)) == 1
        assert label(root) == "ai:needs-human-decision"
    assert not intent.exists() and not (work / "dispatch.json").exists()


@pytest.mark.parametrize("conflict_first,capped", [(False, False), (True, False), (False, True)])
def test_review_retries_partial_edit_after_merge_result_changes(branches, conflict_first, capped):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    ready, changes = "ai:ready-for-human", "ai:changes-requested"
    first, final = (changes, ready) if conflict_first else (ready, changes)
    if capped:
        final = "ai:max-iterations"
        with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
            config.write("max_iterations=1\n")
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    if conflict_first:
        advance()
    interrupt_review_edit(root, env)
    body, = reports(root)
    assert label(root).splitlines() == ["ai:reviewing", first]
    assert (work / "dispatch.json").exists()
    if conflict_first:
        git("revert", "--no-edit", "HEAD")
    advance(not conflict_first)
    harvest_without_dispatch(root, env)
    assert label(root) == final and reports(root)[0] == body
    assert len(reports(root)) == 1 + capped
    if capped:
        assert reports(root)[1].startswith(pipeline.ITERATION_LIMIT_MARKER)
    assert not (work / "dispatch.json").exists()
    calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
    edit = [args for args in calls if args[:3] == ["gh", "pr", "edit"]][-1]
    removed = [edit[i + 1] for i, flag in enumerate(edit) if flag == "--remove-label"]
    assert sorted(removed) == sorted([first, "ai:reviewing"])
    if final == changes:
        run_tick(root, env, "pr:7")
        wait_for_engine_result(work)
        assert (root / "launches").read_text() == "fix\n"


@pytest.mark.parametrize("kind", ["comment", "submitted", "outsider", "none"])
def test_successful_review_post_rechecks_new_request(branches, kind):
    root, env, _, advance = branches
    work = root / ".claude/worktrees/pr-7"
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write('approved_reviewers=["alice"]\n')
    advance(False)
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    # GitHub accepts the approval, then another reviewer speaks before the label edit.
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    original = gh.read_text()
    hook = '    if os.environ.get("LOSE_RESPONSE"):'
    assert original.count(hook) == 1
    request = newer_request(kind)
    gh.write_text(original.replace(hook, f'''
    (root / "delivered").touch()
    if {kind!r} == "comment":
        (root / "reports.json").write_text(json.dumps(reports + [{request!r}]))
    elif {kind!r} != "none":
        (root / "context.json").write_text(json.dumps({request!r}))
''' + hook))
    harvest_without_dispatch(root, env)
    assert (root / "delivered").exists()
    assert len(reports(root)) == 1 + (kind == "comment")
    assert not (work / "dispatch.json").exists() and not (root / "launches").exists()
    assert label(root) == ("ai:changes-requested" if kind in ("comment", "submitted") else "ai:ready-for-human")


@pytest.mark.parametrize("change", [
    "comment", "submitted", "lost-reply", "outsider", "reapplied", "corrupt", "unreadable",
    "conflict", "conflict-reapplied",
])
def test_partial_review_handoff_rechecks_request(branches, change):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write('approved_reviewers=["alice"]\n')
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    advance()
    if change == "lost-reply":
        harvest_without_dispatch(root, dict(env, LOSE_RESPONSE="1"))
    else:
        interrupt_review_edit(root, env)
    partial = label(root)
    assert partial.splitlines() == ["ai:reviewing"] + ["ai:changes-requested"] * (change != "lost-reply")
    marker = (work / "dispatch.json").read_bytes()
    if not change.startswith("conflict"):
        git("revert", "--no-edit", "HEAD")
        advance(False)
    request = "Check the timeout."
    if change in ("comment", "lost-reply"):
        (root / "reports.json").write_text(json.dumps(reports(root) + [request]))
    elif change in ("submitted", "outsider"):
        reviewer = "alice" if change == "submitted" else "bob"
        review = dict(source("A", body=request), author={"login": reviewer},
                      state="CHANGES_REQUESTED", submittedAt="2026-01-02T00:00:00Z", commit=None)
        (root / "context.json").write_text(json.dumps({
            "pr": {"body": "PR", "closingIssuesReferences": []}, "issues": {},
            "discussion": {"PR": {"reviews": [[review]]}},
        }))
    elif change.endswith("reapplied"):
        set_label_events(root, "ai:changes-requested", "ai:changes-requested")
    elif change == "corrupt":
        (work.parent / ".tick-state/conflict-handoffs/pr-7.json").write_text("{")
    elif change == "unreadable":
        (root / "fail-pickup").touch()
    history = reports(root)
    harvest_without_dispatch(root, env)
    assert reports(root) == history
    if change in ("reapplied", "conflict-reapplied", "corrupt", "unreadable"):
        assert label(root) == partial and (work / "dispatch.json").read_bytes() == marker
    elif change == "outsider":
        assert label(root) == "ai:ready-for-human" and not work.exists()
    elif change == "conflict":
        assert label(root) == "ai:changes-requested" and not work.exists()
    else:
        assert label(root) == "ai:changes-requested" and not work.exists()
        run_tick(root, env, "pr:7")
        dispatch = json.loads((work / "dispatch.json").read_text())
        assert dispatch["review_sha256"] == pipeline.review_reports.digest(request)


@pytest.mark.parametrize("with_request", [False, True])
def test_capped_recovery_keeps_a_request_before_the_first_label_write(branches, with_request):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write("max_iterations=1\n")
    advance()
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    harvest_without_dispatch(root, dict(env, LOSE_RESPONSE="1"))
    review, = reports(root)
    if with_request:
        (root / "reports.json").write_text(json.dumps([review, "Keep the timeout."]))
    (root / "fail-label").touch()
    harvest_without_dispatch(root, env)
    assert label(root) == "ai:reviewing"
    notice = reports(root)[-1]
    assert notice.startswith(pipeline.ITERATION_LIMIT_MARKER)
    (root / "fail-label").unlink()
    (root / "reports.json").write_text(json.dumps([review, notice]))
    git("revert", "--no-edit", "HEAD")
    advance(False)
    for _ in range(2):
        harvest_without_dispatch(root, env)
        if with_request:
            assert label(root) == "ai:reviewing" and (work / "dispatch.json").exists()
        else:
            assert label(root) == "ai:ready-for-human" and not work.exists()
        assert reports(root) == [review, notice]
        assert not (root / "launches").exists()
    if not with_request:
        (root / "reports.json").write_text(json.dumps([review, notice, "A later independent comment."]))
        run_tick(root, env, "pr:7")
        assert label(root) == "ai:ready-for-human" and not (root / "launches").exists()


@pytest.mark.parametrize("change,conflict", [
    ("same", False), ("replace", False), ("replace", True), ("edit", True), ("withdraw", True),
    ("budget", False), ("answer", False), ("setup", False), ("lost-setup", False),
    ("modified-question", False), ("changed-answer", False),
])
def test_clean_approval_request_must_match_at_fixer_pickup(branches, change, conflict):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    harvest_without_dispatch(root, dict(env, LOSE_RESPONSE="1"))
    review, = reports(root)
    request = source("selected", body="Keep the timeout.")
    (root / "reports.json").write_text(json.dumps([review, request]))
    harvest_without_dispatch(root, env)
    assert label(root) == "ai:changes-requested" and not work.exists()
    record = json.loads((work.parent / ".tick-state/conflict-handoffs/pr-7.json").read_text())
    assert record["approved_request"]["source"] == pipeline.approved_input_identity(request)
    if conflict:
        advance()
    if change == "budget":
        with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
            config.write("max_iterations=1\n")
    if change in ("answer", "setup", "lost-setup", "modified-question", "changed-answer"):
        if change == "answer":
            run_tick(root, dict(env, RESOLUTION="ambiguous"), "pr:7")
            assert launched_refs(root) == {"C1"}
            run_tick(root, env, "pr:7")
        else:
            (root / "protected").touch()
            if change == "lost-setup":
                assert tick_with(root, env, """
relabel = tick._relabel_with_context
def stop(*args, **kwargs):
    relabel(*args, **kwargs)
    os.kill(os.getpid(), signal.SIGKILL)
tick._relabel_with_context = stop""").returncode < 0
            else:
                run_tick(root, env, "pr:7")
            (root / "protected").unlink()
        assert label(root) == "ai:needs-human-decision", reports(root)
        reply = "Use the longer timeout."
        history = reports(root)
        if change == "modified-question":
            history[-1] += " Updated."
        (root / "reports.json").write_text(json.dumps([*history, reply]))
        if change == "changed-answer":
            assert tick_with(root, env, "tick._dispatch_one_fixer = lambda **kwargs: None").returncode == 0
            assert label(root) == "ai:changes-requested"
            (root / "reports.json").write_text(json.dumps([*history, "Ignore the timeout."]))
        if change in ("modified-question", "changed-answer"):
            for _ in range(2):
                run_tick(root, env, "pr:7")
                assert not (root / "launches").exists()
            return
        run_tick(root, env, "pr:7")
        assert label(root) == "ai:fixing", tick_log_text(root)
        wait_for_engine_result(work)
        assert reply in (work / "prompt.txt").read_text()
        return
    if change in ("replace", "budget"):
        request = dict(request, id="replacement", body="Remove the timeout.")
    elif change == "edit":
        request = dict(request, body="Remove the timeout.")
    (root / "reports.json").write_text(json.dumps([review] if change == "withdraw" else [review, request]))
    run_tick(root, env, "pr:7")
    if change == "same":
        assert launched_refs(root) == {"C1"}
    else:
        for _ in range(3):
            assert not (root / "launches").exists(), label(root)
            assert label(root) in ("ai:changes-requested", "ai:needs-human-decision")
            assert not (root / "pushes.jsonl").exists()
            assert not any(isinstance(c, str) and c.startswith(pipeline.ITERATION_LIMIT_MARKER) for c in reports(root))
            run_tick(root, env, "pr:7")



@pytest.mark.parametrize("change", ["withdraw", "replace", "same", "before-add", "submitted-edit"])
def test_request_selected_during_review_recovery_survives_another_failure(branches, change):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    marker = work / "dispatch.json"
    record = work.parent / ".tick-state/conflict-handoffs/pr-7.json"
    fail = root / "fail-label"
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write('approved_reviewers=["alice"]\n')
    advance()
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    if change == "before-add":
        fail.touch()
        harvest_without_dispatch(root, env)
    else:
        interrupt_review_edit(root, env)
    partial = label(root)
    assert partial == ("ai:reviewing" if change == "before-add" else "ai:reviewing\nai:changes-requested")
    approved, = reports(root)
    original = json.loads(record.read_text())
    dispatch = marker.read_bytes()
    request = source("selected", body="Keep the timeout.")
    if change == "submitted-edit":
        context = newer_request("submitted")
        request = context["discussion"]["PR"]["reviews"][0][0]
        (root / "context.json").write_text(json.dumps(context))
    else:
        (root / "reports.json").write_text(json.dumps([approved, request]))
    fail.touch()
    harvest_without_dispatch(root, env)
    fail.unlink()
    assert label(root) == partial and marker.read_bytes() == dispatch
    saved = json.loads(record.read_text())
    git("revert", "--no-edit", "HEAD")
    advance(False)
    if change == "replace":
        (root / "reports.json").write_text(json.dumps([approved, dict(request, id="replacement")]))
    elif change == "submitted-edit":
        context["discussion"]["PR"]["reviews"][0][0] = dict(request, body="Remove the timeout.")
        (root / "context.json").write_text(json.dumps(context))
    elif change != "same":
        (root / "reports.json").write_text(json.dumps([approved]))
    history = reports(root)
    harvest_without_dispatch(root, env)
    if change == "same":
        assert label(root) == "ai:changes-requested" and not marker.exists()
    else:
        assert label(root) == partial and marker.read_bytes() == dispatch
        harvest_without_dispatch(root, env)
        assert label(root) == partial and json.loads(record.read_text()) == saved
    assert reports(root) == history and not (root / "launches").exists()
    assert saved == {**original, "approved_request": {
        "source": pipeline.approved_input_identity(request),
        "body": pipeline.review_reports.digest(request["body"]),
    }}


@pytest.mark.parametrize("current_conflict,change", [(True, "withdraw"), (False, "withdraw"), (True, "replace")])
def test_withdrawal_after_review_handoff_cannot_start_a_conflict_fix(branches, current_conflict, change):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    advance()
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    interrupt_review_edit(root, env)
    approved, = reports(root)
    request = source("selected", body="Keep the timeout.")
    (root / "reports.json").write_text(json.dumps([approved, request]))
    harvest_without_dispatch(root, env)
    assert label(root) == "ai:changes-requested" and not work.exists()
    if not current_conflict:
        git("revert", "--no-edit", "HEAD")
        advance(False)
    replacement = [dict(request, id="replacement")] if change == "replace" else []
    (root / "reports.json").write_text(json.dumps([approved, *replacement]))
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:needs-human-decision"
    assert "request" in reports(root)[-1] and "missing" in reports(root)[-1]
    history = reports(root)
    run_tick(root, env, "pr:7")
    assert not (root / "launches").exists() and reports(root) == history
    assert not (root / "pushes.jsonl").exists() and not (work / "dispatch.json").exists()


@pytest.mark.parametrize("recover", [True, False])
def test_failed_approval_restoration_uses_existing_attempts_and_cap(branches, recover):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    marker = work / "dispatch.json"
    counter = work.parent / "7-attempts"
    intent = Path(tick._terminal_intent_path(str(work.parent), "pr", 7))
    advance()
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    interrupt_review_edit(root, env)
    approval, = reports(root)
    assert label(root) == "ai:reviewing\nai:changes-requested"
    assert counter.read_text().strip() == "1"
    git("revert", "--no-edit", "HEAD")
    advance(False)
    fail = root / "fail-label"
    fail.touch()
    dispatch = marker.read_bytes()
    for attempt in range(2, 3 if recover else pipeline.MAX_DISPATCH_ATTEMPTS + 1):
        harvest_without_dispatch(root, env)
        assert int(counter.read_text()) == attempt and not intent.exists()
        assert marker.read_bytes() == dispatch and reports(root) == [approval]
    if not recover:
        harvest_without_dispatch(root, env)
        assert json.loads(intent.read_text())["kind"] == "cap"
        saved = intent.read_bytes()
        harvest_without_dispatch(root, env)
        assert intent.read_bytes() == saved and marker.read_bytes() == dispatch
        assert reports(root) == [approval, pipeline.render_cap_escalation_comment(
            stage="review", failures=pipeline.MAX_DISPATCH_ATTEMPTS + 1,
        )]
    fail.unlink()
    harvest_without_dispatch(root, env)
    assert label(root) == ("ai:ready-for-human" if recover else "ai:needs-human-decision")
    assert not marker.exists() and not intent.exists() and not counter.exists()
    assert len(reports(root)) == (1 if recover else 2) and not (root / "launches").exists()


@pytest.mark.parametrize("kind,initial,change,target", [
    ("comment", "lost", "retry", "clean"), ("submitted", "ready", "retry", "clean"),
    ("comment", "released", "retry", "clean"), ("submitted", "released", "reapplied", "clean"),
    ("comment", "lost", "withdrawn", "clean"), ("submitted", "ready", "replaced", "clean"),
    ("comment", "lost", "retry", "conflict"), ("submitted", "ready", "retry", "conflict"),
    ("comment", "lost", "withdrawn", "conflict"), ("submitted", "ready", "replaced", "conflict"),
    ("submitted", "ready", "reapplied", "conflict"),
    ("comment", "lost", "withdrawn", "capped"), ("comment", "lost", "retry", "capped"),
])
def test_interrupted_handoff_to_new_request(branches, kind, initial, change, target):
    root, env, _, advance = branches
    work = root / ".claude/worktrees/pr-7"
    busy, ready, requested = "ai:reviewing", "ai:ready-for-human", "ai:changes-requested"
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write('approved_reviewers=["alice"]\n')
    advance(False)
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    if initial == "lost":
        harvest_without_dispatch(root, dict(env, LOSE_RESPONSE="1"))
    else:
        interrupt_review_edit(root, env)
    old = [busy] if initial == "lost" else [busy, ready]
    assert label(root).splitlines() == old
    approval, = reports(root)
    request = newer_request(kind)
    if kind == "comment":
        (root / "reports.json").write_text(json.dumps([approval, request]))
    else:
        (root / "context.json").write_text(json.dumps(request))
    set_label_events(root, *old)
    # The replacement adds requested before the transport fails. GitHub may
    # already have removed the reviewing label when the reply is lost.
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    original = gh.read_text()
    hook = 'if a[:2] == ["pr", "edit"] and (root / "fail-label").exists():'
    partial = ([ready] if initial == "released" else old) + [requested]
    gh.write_text(original.replace(hook, f'''
if a[:2] == ["pr", "edit"] and "ai:changes-requested" in a:
    (root / "label").write_text({chr(10).join(partial)!r})
    sys.exit(1)
''' + hook))
    harvest_without_dispatch(root, env)
    gh.write_text(original)
    assert label(root).splitlines() == partial
    set_label_events(root, *old, requested, *([requested] if change == "reapplied" else []))
    if change == "withdrawn":
        (root / "reports.json").write_text(json.dumps([approval]))
    if change == "replaced":
        request["discussion"]["PR"]["reviews"][0][0]["id"] = "replacement"
        (root / "context.json").write_text(json.dumps(request))
    if target != "clean":
        advance()
    if target == "capped":
        with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
            config.write("max_iterations=1\n")
    history = reports(root)
    marker = (work / "dispatch.json").read_bytes() if initial != "released" else None
    # Only the launch matters here. Stop the fixture after recording it
    # instead of running the conflict resolver.
    (gh.parent / "claude").write_text(
        f"#!{sys.executable}\nfrom pathlib import Path\n"
        f"with Path({str(root / 'launches')!r}).open('a') as log:\n    log.write('fix\\n')\n"
        "print('{}')\n"
    )
    if initial == "released":
        run_tick(root, env, "pr:7")
    else:
        harvest_without_dispatch(root, env)
    if target == "capped" and change == "retry":
        assert label(root) == "ai:max-iterations" and not (root / "launches").exists()
        assert reports(root)[:-1] == history
        assert reports(root)[-1].startswith(pipeline.ITERATION_LIMIT_MARKER)
        return
    assert reports(root) == history
    if change != "retry":
        assert label(root).splitlines() == partial and not (root / "launches").exists()
        assert marker is None or (work / "dispatch.json").read_bytes() == marker
        return
    if initial != "released":
        assert label(root) == requested and not (work / "dispatch.json").exists()
        run_tick(root, env, "pr:7")
    assert label(root) == "ai:fixing"
    dispatch = json.loads((work / "dispatch.json").read_text())
    assert dispatch["review_sha256"] == pipeline.review_reports.digest("Check the timeout.")
    wait_for_engine_result(work)
    assert (root / "launches").read_text() == "fix\n"


@pytest.mark.parametrize("stage,change", [
    ("branch", "transfer"), ("branch", "clean"), ("branch", "posted"),
    ("branch", "owned"), ("stage", "transfer"), ("stage", "owned"),
])
def test_rediscovered_conflict_rechecks_ownership_before_refusal(branches, stage, change):
    root, env, _, advance = branches
    work = root / ".claude/worktrees/pr-7"
    clean = env["LOOP_TEST_BASE"]
    advance()
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    harvest_without_dispatch(root, env)
    assert label(root) == "ai:changes-requested" and not work.exists()
    # The current pair must protect the handoff even if there is no cached result.
    (work.parent / ".tick-state/mergeability/pr-7.json").unlink()
    binary = Path(env["PATH"].split(os.pathsep)[0])
    if stage == "branch":
        gh = binary / "gh"
        hook = 'elif a[:2] == ["api", "repos/example/loop/branches/fix"]:'
        posted = '    if os.environ.get("LOSE_RESPONSE"):'
        gh.write_text(gh.read_text().replace(hook, hook + '''
    (root / "refused").touch()
    if os.environ["CHANGE"] == "transfer":
        (root / "label").write_text("ai:fixing")
    if os.environ["CHANGE"] == "clean":
        import subprocess
        subprocess.run([os.environ["LOOP_TEST_GIT"], "--git-dir", os.environ["LOOP_TEST_REMOTE"],
                        "update-ref", "refs/heads/main", os.environ["CLEAN"]], check=True)
''').replace(posted, '''
    if os.environ["CHANGE"] == "posted":
        (root / "label").write_text("ai:fixing")
''' + posted))
        (root / "protected").touch()
    else:
        shim = binary / "git"
        hook = 'case "$arg" in'
        shim.write_text(shim.read_text().replace(hook, hook + '''
        --squash)
            : >"$LOOP_TEST_ROOT/refused"
            if [ "$CHANGE" = transfer ]; then printf %s ai:fixing >"$LOOP_TEST_ROOT/label"; fi
            exit 128 ;;
'''))
    before = workflow_edits(root)
    run_tick(root, dict(env, CHANGE=change, CLEAN=clean), "pr:7", check=False)
    assert (root / "refused").exists() and not (root / "launches").exists()
    assert not (work / "dispatch.json").exists()
    assert len(reports(root)) == 1 + (change in ("owned", "posted"))
    if change == "owned":
        assert label(root) == "ai:needs-human-decision"
    else:
        assert "ai:needs-human-decision" not in workflow_edits(root)[len(before):]
        assert label(root) == ("ai:changes-requested" if change == "clean" else "ai:fixing")


@pytest.mark.parametrize("conflict_first", [False, True])
def test_interrupted_replacement_releases_review_source_first(branches, conflict_first):
    root, env, git, advance = branches
    ready, changes = "ai:ready-for-human", "ai:changes-requested"
    first, second = (changes, ready) if conflict_first else (ready, changes)
    work = root / ".claude/worktrees/pr-7"
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    if conflict_first:
        advance()
    interrupt_review_edit(root, env)
    assert label(root).splitlines() == ["ai:reviewing", first]
    body, = reports(root)
    if conflict_first:
        git("revert", "--no-edit", "HEAD")
    advance(not conflict_first)
    # The replacement adds its destination and drops reviewing, then fails
    # before removing the earlier destination. Review custody ends here.
    set_label_events(root, "ai:reviewing", first)
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    original = gh.read_text()
    hook = 'if a[:2] == ["pr", "edit"] and (root / "fail-label").exists():'
    gh.write_text(original.replace(hook, f'''
if a[:2] == ["pr", "edit"] and "ai:reviewing" in a:
    (root / "label").write_text({first!r} + "\\n" + a[a.index("--add-label") + 1])
    sys.exit(1)
''' + hook))
    harvest_without_dispatch(root, env)
    gh.write_text(original)
    assert label(root).splitlines() == [first, second]
    set_label_events(root, "ai:reviewing", first, second)
    run_tick(root, env, "pr:7")
    assert reports(root) == [body]
    assert label(root) == (ready if conflict_first else "ai:fixing")


@pytest.mark.parametrize("retry", ["reviewing", "pickup", "push", "transfer", "destination", "wrong-record"])
def test_attempt_cap_recovers_partial_review_edit(branches, retry):
    root, env, _, advance = branches
    work = root / ".claude/worktrees/pr-7"
    marker = work / "dispatch.json"
    intent = Path(tick._terminal_intent_path(str(work.parent), "pr", 7))
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    dispatch = marker.read_bytes()
    (work.parent / "7-attempts").write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS - 1))
    interrupt_review_edit(root, env)
    verdict, = reports(root)
    assert label(root) == "ai:reviewing\nai:ready-for-human"

    # A conflict changes the destination. Both the replacement and hold edits fail.
    advance()
    failure = root / "fail-label"
    failure.touch()
    harvest_without_dispatch(root, env)
    assert json.loads(intent.read_text())["kind"] == "cap" and marker.read_bytes() == dispatch
    path = work.parent / ".tick-state/review-labels/pr-7.json"
    record = path.read_bytes()
    assert json.loads(record)["destinations"] == ["ai:changes-requested", "ai:ready-for-human"]
    before = reports(root)
    edits = workflow_edits(root)
    if retry == "pickup":
        (root / "label").write_text("ai:implemented\nai:ready-for-human")
    elif retry == "push":
        (root / "published-head").write_text("a" * 40)
    elif retry in ("transfer", "destination"):
        (root / "label").write_text("ai:reviewing\nai:fixing" if retry == "transfer" else "ai:ready-for-human")
    elif retry == "wrong-record":
        path.write_text(json.dumps(dict(json.loads(record), dispatch_id="another-review")))
        harvest_without_dispatch(root, env)
        assert reports(root) == before and workflow_edits(root) == edits
        assert intent.exists() and marker.read_bytes() == dispatch
        path.write_bytes(record)
    else:
        # A failed resume must keep both the dispatch and its terminal decision.
        harvest_without_dispatch(root, env)
        assert intent.exists() and marker.read_bytes() == dispatch
        assert reports(root) == before and len(before) == 2

    failure.unlink()
    previous = label(root)
    harvest_without_dispatch(root, env)
    if retry in ("transfer", "destination"):
        assert label(root) == previous and reports(root) == before and workflow_edits(root) == edits
    elif retry == "push":
        assert label(root) == "ai:implemented" and reports(root) == before
    else:
        assert label(root) == "ai:needs-human-decision"
        assert reports(root) == [verdict, pipeline.render_cap_escalation_comment(
            stage="review", failures=pipeline.MAX_DISPATCH_ATTEMPTS + 1,
        )]
        calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
        edit = [args for args in calls if args[:3] == ["gh", "pr", "edit"]][-1]
        removed = [edit[i + 1] for i, flag in enumerate(edit) if flag == "--remove-label"]
        assert sorted(removed) == sorted(previous.splitlines())
    assert not marker.exists() and not intent.exists() and not path.exists()


@pytest.mark.parametrize("extra", ["ai:ready-for-human", "ai:fixing"])
def test_review_refuses_unproven_partial_edit(branches, extra):
    root, env, _, advance = branches
    run_tick(root, env, "pr:7")
    work = root / ".claude/worktrees/pr-7"
    wait_for_artifact(work / "completion.json")
    run_tick(root, dict(env, LOSE_RESPONSE="1"), "pr:7")
    body, = reports(root)
    advance()
    (root / "label").write_text("ai:reviewing\n" + extra)
    harvest_without_dispatch(root, env)
    assert workflow_edits(root) == ["ai:reviewing"] and reports(root) == [body]
    assert (work / "dispatch.json").exists()


@pytest.mark.parametrize("target", ["--all", "main:other", "@{-1}", "bad..ref", "refs/heads/*"])
def test_review_rejects_malformed_target_before_fetch(tmp_path, monkeypatch, target):
    monkeypatch.setattr(tick, "WT_ROOT", str(tmp_path))
    monkeypatch.setattr(tick, "gh_text", lambda *args: target)
    monkeypatch.setattr(tick, "_fetch", lambda *args: pytest.fail("unsafe target reached fetch"))
    tick._dispatch_one_reviewer(pr_number=7, pre_label="ai:implemented")


@pytest.mark.parametrize("target,retarget", [("release/v1+patch", False), ("版本/修正", True)])
def test_review_git_target_through_ready_refresh(branches, target, retarget):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    git("check-ref-format", "--branch", target)
    # A local tag can shadow the shorthand name of a remote-tracking ref.
    git("tag", f"origin/{target}", env["LOOP_TEST_SHA"])
    git("push", env["LOOP_TEST_REMOTE"], f"main:refs/heads/{target}")
    if retarget:
        run_tick(root, env, "pr:7")
        wait_for_artifact(work / "completion.json")
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    gh.write_text(gh.read_text().replace('"baseRefName": "main"', f'"baseRefName": "{target}"'))
    if retarget:
        harvest_without_dispatch(root, env)
        assert label(root) == "ai:implemented" and not reports(root)
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    marker = json.loads((work / "dispatch.json").read_text())
    assert marker["base_ref"] == target
    assert marker["base_sha"] == marker["base_tip_sha"] == env["LOOP_TEST_BASE"]
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:ready-for-human"
    tip = advance(False)
    git("push", env["LOOP_TEST_REMOTE"], f"main:refs/heads/{target}")
    assert "stop=true" in run_tick(root, env, "--only", "pr:7").stderr
    cache = work.parent / ".tick-state/mergeability/pr-7.json"
    assert json.loads(cache.read_text())["base_sha"] == tip
    assert len(reports(root)) == 1 and target in reports(root)[0]


@pytest.mark.parametrize("when", ["before-post", "after-post"])
def test_target_conflict_during_publication_rechecks_before_approval(branches, when):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    old = env["LOOP_TEST_BASE"]
    new = advance()
    if when == "before-post":
        # A fetch can succeed without updating a remote-tracking ref.
        stale = env.copy()
        del stale["LOOP_TEST_FETCH_REMOTE"]
        run_tick(root, stale, "pr:7")
        assert reports(root) == []
    else:
        git("--git-dir", env["LOOP_TEST_REMOTE"], "update-ref", "refs/heads/main", old)
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        hook = 'if os.environ.get("LOSE_RESPONSE"):'
        gh.write_text(gh.read_text().replace(hook, f'''
    import subprocess
    subprocess.run([os.environ["LOOP_TEST_GIT"], "--git-dir", os.environ["LOOP_TEST_REMOTE"],
                    "update-ref", "refs/heads/main", {new!r}], check=True)
    {hook}'''))
        run_tick(root, env, "pr:7")
        original, = reports(root)
    assert workflow_edits(root) == ["ai:reviewing"] and (work / "review.json").exists()
    run_tick(root, env, "pr:7")
    wait_for_engine_result(work)
    if when == "after-post":
        assert reports(root) == [original]
    assert workflow_edits(root) == ["ai:reviewing", "ai:changes-requested", "ai:fixing"]
    assert json.loads((work / "dispatch.json").read_text())["base_sha"] == new


@pytest.mark.parametrize("case", ["clean", "no-review", "new-conflict", "conflict"])
def test_ready_refresh_uses_fetched_tip_with_narrow_mapping(branches, case):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    if case == "no-review":
        # A spurious conflict here would publish a setup refusal and take a hold.
        (root / "label").write_text("ai:ready-for-human")
    else:
        run_tick(root, env, "pr:7")
        wait_for_artifact(work / "completion.json")
        run_tick(root, env, "pr:7")
    assert label(root) == "ai:ready-for-human"
    previous = reports(root)
    edits = [] if case == "no-review" else workflow_edits(root)
    original = env["LOOP_TEST_BASE"]
    conflict = advance()
    git("config", "remote.origin.fetch", "+refs/heads/fix:refs/remotes/origin/fix")
    git("update-ref", "refs/remotes/origin/main", original if case == "new-conflict" else conflict)
    if case in ("clean", "no-review"):
        git("revert", "--no-edit", "HEAD")
        tip = advance(False)
    else:
        tip = conflict

    run_tick(root, env)
    if tip == conflict:
        assert label(root) == "ai:fixing"
        wait_for_engine_result(work)
        assert json.loads((work / "dispatch.json").read_text())["base_sha"] == tip
        assert workflow_edits(root) == edits + ["ai:changes-requested", "ai:fixing"]
        assert (root / "launches").read_text() == "fix\n"
    else:
        assert label(root) == "ai:ready-for-human" and workflow_edits(root) == edits
        assert not (root / "launches").exists()
    cache = work.parent / ".tick-state/mergeability/pr-7.json"
    assert json.loads(cache.read_text())["base_sha"] == tip
    assert reports(root) == previous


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


@pytest.mark.parametrize("finding,during", [(False, False), (True, False), (False, True)])
def test_conflict_at_review_preserves_verdict_and_all_findings(branches, report, finding, during):
    root, env, git, advance = branches
    if not during:
        base = advance()
    if finding:
        install_reviewer_shim(root, env, report)
    run_tick(root, env, "pr:7")
    work = root / ".claude/worktrees/pr-7"
    wait_for_artifact(work / "completion.json")
    if during:
        base = advance()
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
    if during:
        run_tick(root, env, "pr:7")
        wait_for_artifact(work / "completion.json")
        run_tick(root, env, "pr:7")
        assert label(root) == "ai:ready-for-human"
        assert (root / "launches").read_text() == "fix\n"
        candidate = (root / "published-head").read_text()
        assert candidate != env["LOOP_TEST_SHA"] and candidate in reports(root)[-1]


@pytest.mark.parametrize("route,verdict", [
    ("harvest", "empty"), ("refresh", "minor"), ("harvest", "major"),
    ("refresh", "new-request"), ("harvest", "minor"), ("refresh", "empty"),
    ("harvest", "lost-crlf"), ("refresh", "minor-disagreement"),
])
def test_clean_target_after_conflict_handoff(branches, report, route, verdict):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    if verdict in ("minor", "minor-disagreement"):
        report.update(verdict="ready_for_human")
        report["findings"][0]["severity"] = "minor"
    if verdict in ("major", "minor", "minor-disagreement"):
        install_reviewer_shim(root, env, report)
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    if route == "refresh":
        run_tick(root, env, "pr:7")
        assert label(root) == "ai:ready-for-human"
    advance()
    if route == "refresh":
        # Defer fixer admission after the successful handoff.
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        original = gh.read_text()
        hook = 'if (root / "fail-pickup").exists():'
        gh.write_text(original.replace(hook, 'if label == "ai:changes-requested": sys.exit(1)\n    ' + hook))
        run_tick(root, env, "pr:7")
        gh.write_text(original)
    else:
        if verdict == "lost-crlf":
            harvest_without_dispatch(root, dict(env, LOSE_RESPONSE="1"))
            posted, = reports(root)
            (root / "reports.json").write_text(json.dumps([posted.replace("\n", "\r\n")]))
        harvest_without_dispatch(root, env)
    assert label(root) == "ai:changes-requested" and not work.exists()
    body, = reports(root)
    assert ("changes_requested" if verdict == "major" else "ready_for_human") in body
    git("revert", "--no-edit", "HEAD")
    advance(False)
    if verdict == "new-request":
        (root / "reports.json").write_text(json.dumps([body, "Check the timeout."]))
    if verdict == "minor" and route == "refresh":
        # No paid round remains. Only a remaining conflict would need one.
        with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
            config.write("max_iterations=1\n")
    if verdict == "minor-disagreement":
        # A saved conflict can carry review inputs even after the squash
        # becomes clean. A conflicting merge check needs a retry, not a fixer.
        result = tick_with(root, env, 'tick._merge_paths = lambda *a, **k: ["worker"]')
        assert result.returncode == 0, result.stderr
        assert label(root) == "ai:changes-requested"
        assert not work.exists() and not (root / "launches").exists()
    history = reports(root)
    run_tick(root, env, "--only", "pr:7")
    assert reports(root) == history
    if verdict in ("major", "new-request"):
        assert label(root) == "ai:fixing"
        marker = json.loads((work / "dispatch.json").read_text())
        assert "tree" in marker["publication"]
        assert marker["review_sha256"] == pipeline.review_reports.digest(history[-1])
    else:
        assert label(root) == "ai:ready-for-human"
        assert not work.exists() and not (root / "launches").exists()
        run_tick(root, env, "pr:7")
        assert reports(root) == [body]
        assert [e["stage"] for e in tick_entries(root) if e["action"] == "launch"] == ["review"]
        if verdict == "empty":
            (root / "reports.json").write_text(json.dumps([body, "A later independent comment."]))
            run_tick(root, env, "pr:7")
            assert label(root) == "ai:ready-for-human" and not (root / "launches").exists()


@pytest.mark.parametrize("change", [
    "tip", "head", "retarget", "transfer", "request", "reapplied", "corrupt", "edit", "fetch",
])
def test_restoring_ready_requires_current_conflict_handoff(branches, change):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    conflict = advance()
    harvest_without_dispatch(root, env)
    assert label(root) == "ai:changes-requested"
    body, = reports(root)
    git("revert", "--no-edit", "HEAD")
    advance(False)
    expected = "ai:changes-requested"
    if change == "corrupt":
        receipt = work.parent / ".tick-state/conflict-handoffs/pr-7.json"
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text("{")
    elif change == "reapplied":
        (root / "label-events.json").write_text(json.dumps([
            dict(__typename="LabeledEvent", id=event, createdAt="2026-12-06T10:00:00Z",
                 actor=dict(__typename="User", login="test-owner"), label=dict(name=expected))
            for event in ("LE_0", "LE_1")
        ]))
    elif change == "edit":
        (root / "fail-label").touch()
    elif change == "fetch":
        env["FAIL_FETCH"] = "main"
    else:
        # Change authority after the controller reads the discussion.
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        hook = 'if (root / "live-body").exists():'
        gh.write_text(gh.read_text().replace(hook, f'''
if a[:2] == ["api", "graphql"] and "--slurp" in a and any("reviews(first:" in arg for arg in a):
    with (root / "reads").open("a") as f:
        f.write("x")
    if (root / "reads").read_text() == "xx":
        change = {change!r}
        if change == "tip":
            import subprocess
            subprocess.run([os.environ["LOOP_TEST_GIT"], "--git-dir", os.environ["LOOP_TEST_REMOTE"],
                            "update-ref", "refs/heads/main", {conflict!r}], check=True)
        elif change == "head":
            (root / "published-head").write_text("a" * 40)
        elif change == "retarget":
            (root / "retarget").touch()
        elif change == "transfer":
            (root / "label").write_text("ai:fixing")
        else:
            (root / "reports.json").write_text(json.dumps(reports + ["Check the timeout."]))
if (root / "retarget").exists():
    item["baseRefName"] = "release"
''' + hook))
        if change == "transfer":
            expected = "ai:fixing"
    edits = workflow_edits(root)
    run_tick(root, env, "pr:7")
    assert workflow_edits(root) == edits and label(root) == expected
    assert reports(root) == [body] + ["Check the timeout."] * (change == "request")
    assert not work.exists() and not (root / "launches").exists()
    if change in ("edit", "fetch"):
        (root / "fail-label").unlink(missing_ok=True)
        env.pop("FAIL_FETCH", None)
        run_tick(root, env, "pr:7")
        assert label(root) == "ai:ready-for-human" and reports(root) == [body]


@pytest.mark.parametrize("direction,result", [
    ("request", "clean"), ("request", "conflict"), ("request", "reapplied"),
    ("restore", "clean"), ("restore", "conflict"), ("restore", "new-request"),
    ("restore", "reapplied"), ("restore", "missing"), ("restore", "unproven-request"),
    ("restore", "unknown-event"), ("request", "other-actor"),
    # An approved request and a conflict both preceded the interrupted edit.
    ("request", "withdrawn"), ("request", "withdrawn-conflict"), ("request", "replaced"),
    ("request", "same-request"), ("request", "same-request-conflict"), ("request", "same-request-reapplied"),
    ("request", "withdrawn-on-retry"), ("restore", "withdrawn-on-retry"),
])
def test_interrupted_conflict_transition(branches, report, direction, result):
    root, env, git, advance = branches
    ready, changes = "ai:ready-for-human", "ai:changes-requested"
    report.update(verdict="ready_for_human", findings=[])
    body = review_at(report, env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"], "main")
    requested = result != "withdrawn-on-retry" and result.startswith(("withdrawn", "replaced", "same-request"))
    (root / "reports.json").write_text(json.dumps([body] + ["Check the timeout."] * requested))
    (root / "label").write_text(ready)
    set_label_events(root, ready)
    advance()
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    original = gh.read_text()
    hook = 'if a[:2] == ["pr", "edit"] and (root / "fail-label").exists():'
    # Keep the actual order and IDs of historical additions across label removal.
    gh.write_text(original.replace(hook, r'''
if a[:2] == ["pr", "edit"]:
    destination = a[a.index("--add-label") + 1]
    events = root / "label-events.json"
    timeline = json.loads(events.read_text())
    timeline.append(dict(timeline[0], id="LE_" + str(len(timeline)), label=dict(name=destination)))
    events.write_text(json.dumps(timeline))
    if destination == os.environ["INTERRUPT_LABEL"]:
        labels = root / "label"
        labels.write_text(labels.read_text() + "\n" + destination)
        sys.exit(1)
''' + hook))
    env["INTERRUPT_LABEL"] = changes if direction == "request" else ready
    if direction == "restore":
        # Stop pickup after the forward edit finishes.
        (root / "protected-after-edit").touch()
        gh.write_text(gh.read_text().replace('if (root / "fail-pickup").exists():',
            'if label == "ai:changes-requested" and (root / "protected-after-edit").exists(): sys.exit(1)\n'
            '    if (root / "fail-pickup").exists():'))
        run_tick(root, env, "pr:7")
        (root / "protected-after-edit").unlink()
        assert label(root) == changes
        git("revert", "--no-edit", "HEAD")
        advance(False)
    run_tick(root, env, "pr:7")
    gh.write_text(original)
    partial = label(root)
    assert set(partial.splitlines()) == {ready, changes}
    assert not (root / ".claude/worktrees/pr-7/dispatch.json").exists()
    receipt = root / ".claude/worktrees/.tick-state/conflict-handoffs/pr-7.json"
    assert receipt.exists()
    if result == "withdrawn-on-retry":
        first = json.loads(receipt.read_text())
        (root / "reports.json").write_text(json.dumps([body, "Check the timeout."]))
        (root / "fail-label").touch()
        run_tick(root, env, "--only", "pr:7")
        (root / "fail-label").unlink()
        assert label(root) == partial
        saved = json.loads(receipt.read_text())
        assert saved["edit"] == first["edit"] and saved["previous_requests"] == first["previous_requests"]
        assert "approved_request" not in first and "approved_request" in saved
    if direction == "request" and not result.endswith("conflict"):
        git("revert", "--no-edit", "HEAD")
        advance(False)
    elif direction == "restore" and result == "conflict":
        advance()
    if result in ("new-request", "unproven-request"):
        (root / "reports.json").write_text(json.dumps([body, "Check the timeout."]))
    elif result.startswith("withdrawn"):
        (root / "reports.json").write_text(json.dumps([body]))
    elif result == "replaced":
        (root / "reports.json").write_text(json.dumps([body, "Check the retry."]))
    elif result.endswith("reapplied"):
        set_label_events(root, ready, changes, ready, ready)
    elif result in ("unknown-event", "other-actor"):
        events = root / "label-events.json"
        timeline = json.loads(events.read_text())
        if result == "unknown-event":
            timeline[-1]["id"] = None
        else:
            timeline[-1]["actor"]["login"] = "bob"
        events.write_text(json.dumps(timeline))
    if result in ("missing", "unproven-request"):
        receipt.unlink()
    history = reports(root)
    run_tick(root, env, "--only", "pr:7")
    assert reports(root) == history
    if (result in ("missing", "unproven-request", "unknown-event", "other-actor", "replaced")
            or result.startswith("withdrawn") or result.endswith("reapplied")):
        assert label(root) == partial
        if result == "withdrawn-on-retry":
            run_tick(root, env, "pr:7")
            assert label(root) == partial and json.loads(receipt.read_text()) == saved
        assert not (root / ".claude/worktrees/pr-7").exists() and not (root / "launches").exists()
    elif result == "clean":
        assert label(root) == ready
        run_tick(root, env, "pr:7")
        assert label(root) == ready and reports(root) == [body]
    else:
        assert label(root) == "ai:fixing"
        marker = json.loads((root / ".claude/worktrees/pr-7/dispatch.json").read_text())
        assert marker["review_sha256"] == pipeline.review_reports.digest(history[-1])


@pytest.mark.parametrize("when,change", [
    ("before", "transfer"), ("before", "retarget"), ("before", "clean"),
    ("before", "request"), ("before", "closed"), ("before", "head"),
    ("after", "hold"), ("after", "clean"), ("after", "request"), ("after", "answered"),
    ("after", "answered-head"), ("stable", "lost"), ("stable", "owned"),
])
def test_fixer_limit_rechecks_authority(branches, report, when, change):
    root, env, _, advance = branches
    clean = env["LOOP_TEST_BASE"]
    advance()
    report.update(verdict="ready_for_human", findings=[])
    body = review_at(report, clean, env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([body]))
    (root / "label").write_text("ai:changes-requested")
    if change.startswith("answered"):
        (root / "reports.json").write_text(json.dumps([body, "Please fix this."]))
        (root / "label").write_text("ai:needs-human-decision")
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write("max_iterations=1\n")
    if change == "lost":
        env["LOSE_RESPONSE"] = "1"
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    hook = 'if (root / "live-body").exists():'
    gh.write_text(gh.read_text().replace(hook, f'''
changed = root / "changed"
if "--slurp" in a and any("reviews(first:" in arg for arg in a):
    with (root / "reads").open("a") as f:
        f.write("x")
    if {when!r} == "before" and (root / "reads").read_text() == "xx":
        changed.touch()
if {when!r} == "after" and any(b.startswith("<!-- pr-pipeline:iteration-limit") for b in reports):
    changed.touch()
if changed.exists():
    change = {change!r}
    if change in ("transfer", "hold", "answered"):
        owner = "ai:needs-human-decision" if change == "hold" else "ai:fixing"
        (root / "label").write_text(owner)
        item["labels"] = [dict(name=owner)]
    elif change == "retarget":
        item["baseRefName"] = "release"
    elif change == "closed":
        item["state"] = "CLOSED"
    elif change in ("head", "answered-head"):
        item["headRefOid"] = "a" * 40
    elif change == "request" and "Check the timeout." not in reports:
        (root / "reports.json").write_text(json.dumps(reports + ["Check the timeout."]))
    elif change == "clean":
        import subprocess
        subprocess.run([os.environ["LOOP_TEST_GIT"], "--git-dir", os.environ["LOOP_TEST_REMOTE"],
                        "update-ref", "refs/heads/main", {clean!r}], check=True)
''' + hook))
    run_tick(root, env, "--only", "pr:7")
    if change == "lost":
        assert label(root) == "ai:changes-requested" and len(reports(root)) == 2
        env.pop("LOSE_RESPONSE")
        run_tick(root, env, "pr:7")
    assert (root / "changed").exists() is (when != "stable")
    notices = [b for b in reports(root) if b.startswith(pipeline.ITERATION_LIMIT_MARKER)]
    assert len(notices) == int(when != "before")
    assert workflow_edits(root) == (["ai:max-iterations"] if when == "stable" else [])
    assert not (root / "launches").exists()


def test_fixer_checks_a_ready_review_without_a_local_head(branches, report):
    root, env, git, advance = branches
    server = env["LOOP_TEST_REMOTE"]
    # A different checkout published the reviewed commit.
    head = git("--git-dir", server, "-c", "user.name=Author", "-c", "user.email=a@example.org",
               "commit-tree", "fix^{tree}", "-p", "fix", "-m", "Follow-up")
    git("--git-dir", server, "update-ref", "refs/heads/fix", head)
    env["LOOP_TEST_SHA"] = head
    seed_managed_pr(root, "example/loop", 7, head)
    body = review_at(dict(report, verdict="ready_for_human", findings=[]), advance(), head, "main")
    (root / "reports.json").write_text(json.dumps([body]))
    (root / "label").write_text("ai:changes-requested")
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:fixing"
    wait_for_engine_result(root / ".claude/worktrees/pr-7")
    assert (root / "launches").read_text() == "fix\n"


@pytest.mark.parametrize("change", ["tip", "attached", "paths"])
def test_conflict_staging_requires_the_detached_target_and_matching_index(branches, monkeypatch, change):
    root, env, git, advance = branches
    checkout = root.parent / "staging"
    target = advance()
    git("worktree", "add", "--detach", str(checkout), target)
    if change == "tip":
        # Identical trees and conflict paths do not prove the commit identity.
        target = advance(False)
    elif change == "attached":
        git("-C", str(checkout), "switch", "-c", "attached")
    else:
        monkeypatch.setattr(tick, "_merge_paths", lambda *args, **kwargs: ["other"])
    with pytest.raises(ValueError, match="detached|unmerged paths differ"):
        tick._stage_fixer(str(checkout), "main", target, env["LOOP_TEST_SHA"])


@pytest.mark.parametrize("target_file", [True, False])
def test_file_directory_conflict_uses_the_index_path_for_both_sides(branches, report, target_file):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"

    def add_thing(file):
        thing = root / "thing"
        if file:
            thing.write_text("regular file\n")
        else:
            thing.mkdir()
            (thing / "child").write_text("child file\n")
        git("add", "thing")

    git("switch", "fix")
    add_thing(not target_file)
    git("commit", "-qm", "add reviewed path")
    git("push", env["LOOP_TEST_REMOTE"], "fix")
    head = env["LOOP_TEST_SHA"] = git("rev-parse", "HEAD")
    seed_managed_pr(root, "example/loop", 7, head)
    git("switch", "main")
    report.update(verdict="ready_for_human", findings=[])
    original = review_at(report, env["LOOP_TEST_BASE"], head, "main")
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text("ai:ready-for-human")
    add_thing(target_file)
    base = advance(False)

    env["RESOLUTION"] = "file-directory"
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:fixing", tick_log_text(root)
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    displaced, = marker["review_handoff"]["conflict"]["paths"]
    assert displaced.startswith("thing~") and displaced in (work / "prompt.txt").read_text()
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:reviewing", reports(root)
    wait_for_artifact(work / "completion.json")
    candidate = (root / "published-head").read_text()
    assert git("log", "-1", "--format=%P", candidate) == base
    assert git("show", candidate + ":thing/child") == "child file"
    assert git("show", candidate + ":saved-file") == "regular file"
    assert (root / "launches").read_text() == "fix\n"
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("conflict", [True, False])
def test_ready_uses_the_branch_even_when_a_tag_has_its_name(branches, report, conflict):
    root, env, git, advance = branches
    head, old = env["LOOP_TEST_SHA"], env["LOOP_TEST_BASE"]
    report.update(verdict="ready_for_human", findings=[])
    original = review_at(report, old, head, "main")
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text("ai:ready-for-human")

    stale = advance(not conflict)
    git("update-ref", "refs/remotes/origin/main", stale)
    git("push", env["LOOP_TEST_REMOTE"], stale + ":refs/tags/main")
    if not conflict:
        git("revert", "--no-edit", stale)
    current = advance(conflict)
    run_tick(root, env)

    assert git("rev-parse", "refs/remotes/origin/main") == current
    assert reports(root) == [original]
    if conflict:
        assert label(root) == "ai:fixing"
        work = root / ".claude/worktrees/pr-7"
        wait_for_engine_result(work)
        assert json.loads((work / "dispatch.json").read_text())["base_sha"] == current
    else:
        assert label(root) == "ai:ready-for-human"
        assert not workflow_edits(root) and not (root / "launches").exists()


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
        "pr:9": dict(scope_pr(env, 9, None), state="CLOSED"),
        "issue:8": {**scope_item(8), "closedByPullRequestsReferences": [{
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


@pytest.mark.parametrize("source,failure,args", [
    ("ordinary", "fetch", ("pr:7",)), ("ordinary", "fetch", ("--only", "pr:7")),
    ("ordinary", "fetch", ()), ("advanced", "fetch", ("pr:7",)),
    ("clean", "fetch", ("pr:7",)), ("ordinary", "branch", ("pr:7",)),
    ("ordinary", "worktree", ("pr:7",)), ("clean", "branch", ("pr:7",)),
])
def test_fixer_setup_recovers_a_lost_refusal_without_a_merge_cache(branches, report, source, failure, args):
    root, env, _, advance = branches
    work = root / ".claude/worktrees/pr-7"
    if source == "advanced":
        advance()
        run_tick(root, env, "pr:7")
        wait_for_artifact(work / "completion.json")
        (root / "target-items.json").write_text(json.dumps({"pr:9": dict(scope_pr(env, 9, None), state="CLOSED")}))
        run_tick(root, env, "--only", "pr:9")
        assert label(root) == "ai:changes-requested"
        advance(False)
    else:
        body = review_at(report, advance(source != "clean"), env["LOOP_TEST_SHA"], "main")
        (root / "reports.json").write_text(json.dumps([body]))
        (root / "label").write_text("ai:changes-requested")
    before = reports(root)
    fault = dict(env, LOSE_RESPONSE="1")
    if failure == "fetch":
        fault["FAIL_FETCH"] = "fix"
    elif failure == "branch":
        (root / "protected").touch()
    else:
        shim = Path(env["PATH"].split(os.pathsep)[0]) / "git"
        hook = 'case "$arg" in'
        assert shim.read_text().count(hook) == 1
        shim.write_text(shim.read_text().replace(hook, hook + '''
        worktree) if [ "$FAIL_ADD" = yes ] && [ "$4" = add ]; then exit 128; fi ;;
'''))
        fault["FAIL_ADD"] = "yes"
    run_tick(root, fault, *args)
    accepted = reports(root)
    assert accepted[:-1] == before and pipeline.ESCALATION_MARKER in accepted[-1]
    assert label(root) == "ai:changes-requested"
    (root / "protected").unlink(missing_ok=True)
    run_tick(root, env, *args)
    assert reports(root) == accepted
    assert label(root) == "ai:needs-human-decision"
    assert not (work / "dispatch.json").exists()
    assert not (root / "launches").exists() and not (root / "pushes.jsonl").exists()


@pytest.mark.parametrize("pending", [False, True])
def test_unavailable_target_preserves_conflict_decision(branches, report, pending):
    root, env, _, advance = branches
    report.update(verdict="ready_for_human", findings=[])
    original = review_at(report, env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text("ai:ready-for-human")
    advance()
    if pending:
        run_tick(root, dict(env, FAIL_FETCH="fix", LOSE_RESPONSE="1"), "pr:7")
        assert label(root) == "ai:changes-requested" and len(reports(root)) == 2
    before = reports(root)
    # Let discovery observe the conflict. Fail the next target read at fixer pickup.
    shim = Path(env["PATH"].split(os.pathsep)[0]) / "git-offline"
    hook = 'if os.environ.get("FAIL_FETCH") == branch:'
    assert shim.read_text().count(hook) == 1
    shim.write_text(shim.read_text().replace(hook, '''
        from pathlib import Path
        root = Path(os.environ["LOOP_TEST_ROOT"])
        if branch == "main" and (root / "label").read_text() == "ai:changes-requested" and os.getenv("FAIL_TARGET"):
            (root / "target-offline").touch()
            sys.exit(128)
        ''' + hook))
    run_tick(root, dict(env, FAIL_TARGET="1", LOSE_RESPONSE="1"), "pr:7")
    assert (root / "target-offline").exists()
    assert reports(root) == before and label(root) == "ai:changes-requested"
    # Restore the target. Recover a pending notice or issue one verified refusal.
    run_tick(root, env if pending else dict(env, FAIL_FETCH="fix"), "pr:7")
    assert label(root) == "ai:needs-human-decision"
    assert reports(root)[:len(before)] == before and len(reports(root)) == 2
    assert "Cannot reapply" in reports(root)[1]
    assert not (root / "launches").exists() and not (root / "pushes.jsonl").exists()


@pytest.mark.parametrize("retry_fetch", ["fix", ""])
def test_failed_fixer_fetch_recovers_the_confirmed_conflict_hold(branches, report, retry_fetch):
    root, env, git, advance = branches
    head, old = env["LOOP_TEST_SHA"], env["LOOP_TEST_BASE"]
    report.update(verdict="ready_for_human", findings=[])
    original = review_at(report, old, head, "main")
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text("ai:ready-for-human")
    advance()

    run_tick(root, dict(env, FAIL_FETCH="fix", LOSE_RESPONSE="1"), "pr:7")
    assert label(root) == "ai:changes-requested"
    review, notice = reports(root)
    assert review == original and "Cannot reapply" in notice

    run_tick(root, dict(env, FAIL_FETCH=retry_fetch), "pr:7")
    assert label(root) == "ai:needs-human-decision"
    assert reports(root) == [original, notice]
    assert not (root / "launches").exists() and not (root / "pushes.jsonl").exists()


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


@pytest.mark.parametrize("args", [("pr:7",), ("--only", "pr:7"), ()])
def test_ready_settles_on_a_valid_target_outside_the_push_policy(branches, args):
    root, env, git, _ = branches
    target = "release+stable"
    git("push", env["LOOP_TEST_REMOTE"], f"main:refs/heads/{target}")
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    gh.write_text(gh.read_text().replace('"baseRefName": "main"', f'"baseRefName": "{target}"'))
    (root / "label").write_text("ai:ready-for-human")
    counter = root / ".claude/worktrees/.tick-state/quiescent-counters/queue.txt"
    counter.parent.mkdir(parents=True, exist_ok=True)
    counter.write_text("2")
    result = run_tick(root, env, *args)
    assert "stop=true" in result.stderr, result.stderr
    assert git("rev-parse", f"refs/remotes/origin/{target}") == env["LOOP_TEST_BASE"]
    assert not tick._valid_push_head_ref(target)
    assert not workflow_edits(root) and not (root / "launches").exists()


@pytest.mark.parametrize("args", [("pr:7",), ("--only", "pr:7")])
def test_ready_settles_after_clean_advance_despite_historical_pr_base(branches, args):
    root, env, git, advance = branches
    (root / "label").write_text("ai:ready-for-human")
    previous = env["LOOP_TEST_BASE"]
    current = advance(False)
    assert previous != current
    # A Git ref pattern can also match a tag whose name ends in the full branch ref.
    git("--git-dir", env["LOOP_TEST_REMOTE"], "update-ref", "refs/tags/refs/heads/main", previous)
    # GitHub can retain the historical baseRefOid after the branch advances.
    changed = dict(env, LOOP_TEST_OBSERVATION=json.dumps({"baseRefOid": previous}))
    result = run_tick(root, changed, *args)
    assert git("rev-parse", "origin/main") == current
    assert "stop=true" in result.stderr, result.stderr
    assert not workflow_edits(root) and not (root / "launches").exists()


@pytest.mark.parametrize("args", [("pr:7",), ("--only", "pr:7")])
def test_ready_waits_when_the_branch_moves_during_final_observation(branches, args):
    root, env, git, advance = branches
    (root / "label").write_text("ai:ready-for-human")
    previous = env["LOOP_TEST_BASE"]
    current = advance(False)
    git("--git-dir", env["LOOP_TEST_REMOTE"], "update-ref", "refs/heads/main", previous)
    changed = dict(env, LOOP_TEST_LATE_BASE=current,
                   LOOP_TEST_OBSERVATION=json.dumps({"baseRefOid": previous}))
    result = run_tick(root, changed, *args)
    assert git("rev-parse", "origin/main") == previous
    assert git("--git-dir", env["LOOP_TEST_REMOTE"], "rev-parse", "main") == current
    assert "stop=false" in result.stderr, result.stderr
    assert "stop=true" in run_tick(root, env, *args).stderr
    assert not workflow_edits(root) and not (root / "launches").exists()


@pytest.mark.parametrize("args", [("pr:7",), ("--only", "pr:7")])
@pytest.mark.parametrize("field,value", [
    ("headRefOid", "b" * 40), ("baseRefName", "release"), ("number", 9),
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
        "issue:8": {**scope_item(8), "closedByPullRequestsReferences": [{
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


@pytest.mark.parametrize("start,case", [
    ("unstarted", "repair"), ("answered", "repair"), ("unstarted", "no-change"),
    ("twice", "repair"), ("unstarted", "no-change-withdrawn"),
    ("unstarted", "omitted"), ("unstarted", "removed-review"), ("unstarted", "removed-request"),
    ("unstarted", "no-finding"), ("ordinary", "repair"),
])
def test_clean_retry_preserves_each_outstanding_input(branches, report, start, case):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    receipt = work.parent / ".tick-state/publication/fix-7.json"
    if case == "no-finding":
        report.update(verdict="ready_for_human", findings=[])
    original = review_at(report, advance(start != "ordinary"), env["LOOP_TEST_SHA"], "main")
    request = "Also check the timeout."
    history = root / "reports.json"
    history.write_text(json.dumps([original, request]))
    (root / "label").write_text("ai:changes-requested")
    if start in ("unstarted", "twice"):
        run_tick(root, dict(env, BLOCK_PROMPT="1"), "pr:7")
        assert json.loads(receipt.read_text())["status"] == "unstarted"
        assert not (root / "launches").exists()
    if start == "answered":
        run_tick(root, dict(env, RESOLUTION="ambiguous"), "pr:7")
        wait_for_engine_result(work)
        run_tick(root, env, "pr:7")
        assert label(root) == "ai:needs-human-decision"
        request = "Keep the process check with the timeout."
        history.write_text(json.dumps([*reports(root), request]))
    if start != "ordinary":
        first = json.loads(receipt.read_text())["dispatch"]["review_handoff"]
        assert any(":merge:" in ref for ref in first["finding_refs"])
        git("revert", "--no-edit", "HEAD")
        advance(False)

    if start == "twice":
        run_tick(root, dict(env, BLOCK_PROMPT="1"), "pr:7")
        second = json.loads(receipt.read_text())
        assert second["status"] == "unstarted"
        assert second["dispatch"]["review_handoff"]["conflict"]["paths"] == []
        assert not (root / "launches").exists()
    resolution = "no-change" if case == "no-change-withdrawn" else case
    run_tick(root, dict(env, RESOLUTION=resolution), "pr:7")
    assert label(root) == "ai:fixing", tick_log_text(root)
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    assert "tree" in marker["publication"] and "index" not in marker["publication"]
    handoff = marker["review_handoff"]
    expected = pipeline.fixer_input_handoff(request, kind="approved")["finding_refs"]
    if start != "ordinary" and case != "no-finding":
        expected += pipeline.review_reports.handoff(original)["finding_refs"]
        assert original in (work / "prompt.txt").read_text()
    assert handoff["finding_refs"] == expected
    assert not any(":merge:" in ref for ref in expected)
    if case in ("removed-review", "removed-request", "no-change-withdrawn"):
        history.write_text(json.dumps([request] if case == "removed-review" else [original]))
    # Observe the final report independently of dispatch, as on a second checkout.
    (root / "target-items.json").write_text(json.dumps({"pr:9": {"number": 9, "state": "CLOSED", "labels": []}}))
    run_tick(root, env, "--only", "pr:9")
    if case in ("omitted", "removed-review", "removed-request", "no-change-withdrawn"):
        assert label(root) == "ai:needs-human-decision", reports(root)
        assert not (root / "pushes.jsonl").exists()
        return
    assert label(root) == "ai:revised", reports(root)
    if case == "no-change":
        assert not (root / "pushes.jsonl").exists()
    else:
        assert len((root / "pushes.jsonl").read_text().splitlines()) == 1
    receipt.unlink()
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:reviewing", tick_log_text(root)
    wait_for_artifact(work / "completion.json")
    argv = json.loads((root / "reviewer-argv.json").read_text())
    prompt = next(arg for arg in argv if "Review PR #7" in arg)
    snapshot = prompt.split("Controller finding snapshot for that exact report:\n", 1)[1].splitlines()[0]
    assert json.loads(snapshot) == handoff
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:ready-for-human"


@pytest.mark.parametrize("source,stop", [
    ("both", "recheck"), ("both", "killed"), ("review", "recheck"), ("request", "recheck"),
    ("both", "withdrawn"),
])
def test_target_cleared_before_the_first_receipt_keeps_the_inputs(branches, report, source, stop):
    root, env, git, advance = branches
    if source == "request":
        report.update(verdict="ready_for_human", findings=[])
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    request = "Keep the process check with the timeout."
    history = [original] if source == "review" else [original, request]
    (root / "reports.json").write_text(json.dumps(history))
    (root / "label").write_text("ai:changes-requested")
    git("revert", "--no-edit", "HEAD")
    env["LOOP_TEST_BASE"] = git("rev-parse", "HEAD")
    # Move the real target after a real conflicted squash, before any receipt.
    result = tick_with(root, env, f'''
stage = tick._stage_fixer
def staged(*args):
    result = stage(*args)
    assert result[1]["paths"] == ["worker"]
    subprocess.run([os.environ["LOOP_TEST_GIT"], "push", os.environ["LOOP_TEST_REMOTE"], "main"], check=True)
    return result
tick._stage_fixer = staged
if {stop!r} == "killed":
    tick._pr_launch_allowed = lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)
''')
    assert (result.returncode < 0) == (stop == "killed"), result.stderr
    work = root / ".claude/worktrees/pr-7"
    assert not (work.parent / ".tick-state/publication/fix-7.json").exists()
    assert not (root / "launches").exists()
    if stop == "killed":
        git("worktree", "remove", "--force", str(work))
    if stop == "withdrawn":
        (root / "reports.json").write_text(json.dumps([request]))
    run_tick(root, env, "pr:7")
    if stop == "withdrawn":
        assert label(root) == "ai:needs-human-decision", tick_log_text(root)
        assert not (root / "launches").exists()
        return
    assert label(root) == "ai:fixing", tick_log_text(root)
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    refs = {ref.split(":", 1)[1] for ref in marker["review_handoff"]["finding_refs"]}
    assert refs == {"both": {"C1", "F1"}, "review": {"F1"}, "request": {"C1"}}[source]
    assert "tree" in marker["publication"]
    prompt = (work / "prompt.txt").read_text()
    assert original in prompt and (source == "review" or request in prompt)
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:reviewing", reports(root)
    wait_for_artifact(work / "completion.json")
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:ready-for-human"
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("confirmed", ["harvest", "refresh"])
def test_conflict_found_before_fixer_pickup_keeps_a_minor_finding(branches, report, confirmed):
    root, env, git, advance = branches
    minor = dict(report, verdict="ready_for_human", findings=[dict(report["findings"][0], severity="minor")])
    work = root / ".claude/worktrees/pr-7"
    if confirmed == "harvest":
        advance()
        install_reviewer_shim(root, env, minor)
        run_tick(root, env, "pr:7")
        wait_for_artifact(work / "completion.json")
    else:
        original = review_at(minor, env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"], "main")
        (root / "reports.json").write_text(json.dumps([original]))
        (root / "label").write_text("ai:ready-for-human")
        advance()
    result = tick_with(root, env, "tick._dispatch_one_fixer = lambda **kwargs: None")
    assert result.returncode == 0, result.stderr
    assert label(root) == "ai:changes-requested", tick_log_text(root)
    original, = reports(root)
    (root / "reports.json").write_text(json.dumps([original, "Also check the timeout."]))
    git("revert", "--no-edit", "HEAD")
    advance(False)
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:fixing", tick_log_text(root)
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    assert {ref.split(":", 1)[1] for ref in marker["review_handoff"]["finding_refs"]} == {"C1", "F1"}
    assert original in (work / "prompt.txt").read_text()


@pytest.mark.parametrize("source", ["review", "request"])
@pytest.mark.parametrize("change", ["repair", "no-change"])
@pytest.mark.parametrize("withdrawn", [True, False])
def test_clean_retry_requires_a_single_source_at_harvest(branches, report, source, change, withdrawn):
    root, env, git, advance = branches
    if source == "request":
        report.update(verdict="ready_for_human", findings=[])
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    history = [original] if source == "review" else [original, "Also check the timeout."]
    (root / "reports.json").write_text(json.dumps(history))
    (root / "label").write_text("ai:changes-requested")
    run_tick(root, dict(env, BLOCK_PROMPT="1"), "pr:7")
    work = root / ".claude/worktrees/pr-7"
    receipt = work.parent / ".tick-state/publication/fix-7.json"
    assert json.loads(receipt.read_text())["status"] == "unstarted"
    git("revert", "--no-edit", "HEAD")
    advance(False)
    run_tick(root, dict(env, RESOLUTION=change), "pr:7")
    assert label(root) == "ai:fixing", tick_log_text(root)
    wait_for_engine_result(work)
    handoff = json.loads((work / "dispatch.json").read_text())["review_handoff"]
    if withdrawn:
        (root / "reports.json").write_text(json.dumps(history[:-1]))
    (root / "target-items.json").write_text(json.dumps({"pr:9": {"number": 9, "state": "CLOSED", "labels": []}}))
    run_tick(root, env, "--only", "pr:9")
    assert (root / "pushes.jsonl").exists() == (change == "repair" and not withdrawn)
    if withdrawn:
        assert label(root) == "ai:needs-human-decision", reports(root)
        assert "missing" in reports(root)[-1]
        return
    assert label(root) == "ai:revised", reports(root)
    # Another checkout must rebuild the same snapshot from the comment.
    receipt.unlink()
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:reviewing", tick_log_text(root)
    wait_for_artifact(work / "completion.json")
    prompt = next(arg for arg in json.loads((root / "reviewer-argv.json").read_text()) if "Review PR #7" in arg)
    snapshot = prompt.split("Controller finding snapshot for that exact report:\n", 1)[1].splitlines()[0]
    assert json.loads(snapshot) == handoff


def test_answer_to_a_clean_retry_question_keeps_the_review(branches, report):
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text("ai:changes-requested")
    run_tick(root, dict(env, BLOCK_PROMPT="1"), "pr:7")
    git("revert", "--no-edit", "HEAD")
    advance(False)
    work = root / ".claude/worktrees/pr-7"
    run_tick(root, dict(env, RESOLUTION="ambiguous"), "pr:7")
    wait_for_engine_result(work)
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:needs-human-decision"
    (root / "reports.json").write_text(json.dumps([*reports(root), "Keep the process check."]))
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:fixing", tick_log_text(root)
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    assert {ref.split(":", 1)[1] for ref in marker["review_handoff"]["finding_refs"]} == {"C1", "F1"}


@pytest.mark.parametrize("refusal", ["grant", "evidence", "stale-head"])
@pytest.mark.parametrize("initial", ["ai:ready-for-human", "ai:changes-requested"])
def test_refused_conflict_keeps_its_review(branches, report, refusal, initial):
    root, env, git, advance = branches
    minor = dict(report, verdict="ready_for_human", findings=[dict(report["findings"][0], severity="minor")])
    reviewed = env["LOOP_TEST_BASE"] if refusal == "stale-head" else env["LOOP_TEST_SHA"]
    original = review_at(minor, env["LOOP_TEST_BASE"], reviewed, "main")
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text(initial)
    advance()
    work = root / ".claude/worktrees/pr-7"
    state = work.parent / ".tick-state/publication"
    owner, receipt = state / "pr-7.json", state / "fix-7.json"
    grant = owner.read_bytes()
    if refusal == "grant" and initial == "ai:ready-for-human":
        owner.unlink()
    elif refusal == "grant":
        # Lose the grant after the squash confirms the conflict.
        fault = f"""
stage = tick._stage_fixer
def staged(*args):
    result = stage(*args)
    os.unlink({str(owner)!r})
    tick.unresolved_skill_docs = lambda skills: list(skills)
    return result
tick._stage_fixer = staged"""
    elif refusal == "evidence":
        receipt.write_text(json.dumps({"status": "published"}))
    if refusal == "grant" and initial == "ai:changes-requested":
        assert tick_with(root, env, fault).returncode == 0
    else:
        run_tick(root, env, "pr:7")
    assert label(root) == "ai:needs-human-decision", tick_log_text(root)
    assert "conflict-setup" in reports(root)[-1] and not (root / "launches").exists()
    owner.write_bytes(grant)
    git("revert", "--no-edit", "HEAD")
    advance(False)
    (root / "reports.json").write_text(json.dumps([*reports(root), "Also check the timeout."]))
    run_tick(root, env, "pr:7")
    if refusal != "grant":
        # The controller cannot prove what the review still requires. Another
        # answer alone cannot drop it. A new review can.
        assert label(root) == "ai:needs-human-decision" and not (root / "launches").exists()
        assert ("No trusted review" if refusal == "stale-head" else "prior fixer evidence") in reports(root)[-1]
        return
    assert label(root) == "ai:fixing", tick_log_text(root)
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    assert {ref.split(":", 1)[1] for ref in marker["review_handoff"]["finding_refs"]} == {"C1", "F1"}
    assert original in (work / "prompt.txt").read_text()


@pytest.mark.parametrize("change", ["repair", "no-change"])
@pytest.mark.parametrize("withdrawn", [True, False])
def test_adopted_conflict_checks_both_sources_at_harvest(branches, report, change, withdrawn):
    root, env, git, advance = branches
    minor = dict(report, verdict="ready_for_human", findings=[dict(report["findings"][0], severity="minor")])
    original = review_at(minor, env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text("ai:ready-for-human")
    advance()
    work = root / ".claude/worktrees/pr-7"
    (work.parent / ".tick-state/publication/pr-7.json").unlink()
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:needs-human-decision" and "No rewrite permission" in reports(root)[-1]
    adopted = subprocess.run([sys.executable, str(Path(__file__).with_name("adopt.py")), "pr:7"],
                             cwd=root, env=env, text=True, capture_output=True, timeout=60)
    assert adopted.returncode == 0, adopted.stderr
    git("revert", "--no-edit", "HEAD")
    advance(False)
    history = [*reports(root), "Also check the timeout."]
    (root / "reports.json").write_text(json.dumps(history))
    run_tick(root, dict(env, RESOLUTION=change), "pr:7")
    assert label(root) == "ai:fixing", tick_log_text(root)
    wait_for_engine_result(work)
    if withdrawn:
        (root / "reports.json").write_text(json.dumps(history[:-1]))
    (root / "target-items.json").write_text(json.dumps({"pr:9": {"number": 9, "state": "CLOSED", "labels": []}}))
    run_tick(root, env, "--only", "pr:9")
    assert label(root) == ("ai:needs-human-decision" if withdrawn else "ai:revised"), reports(root)
    assert (root / "pushes.jsonl").exists() == (change == "repair" and not withdrawn)


@pytest.mark.parametrize("change", ["removed", "edited", "other-source", "dismissed", "revoked", "newer", "intact"])
def test_request_selected_for_a_conflict_cannot_change_before_launch(branches, report, change):
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    config = Path(env["PR_PIPELINE_CONFIG"])
    settings = config.read_text()
    config.write_text(settings + 'approved_reviewers=["alice"]\n')
    request = dict(source("A", body="Include the timeout."), author={"login": "alice"},
                   createdAt="2026-01-02T00:00:00Z")
    pages = {"reviews": [[]]}
    history = [original]
    if change == "dismissed":
        request.update(state="CHANGES_REQUESTED", submittedAt=request["createdAt"], commit=None)
        pages["reviews"][0].append(request)
    else:
        history.append(request)
    context = root / "context.json"

    def save():
        (root / "reports.json").write_text(json.dumps(history))
        context.write_text(json.dumps({"pr": {"body": "PR", "closingIssuesReferences": []}, "issues": {},
                                       "discussion": {"PR": pages}}))

    save()
    (root / "label").write_text("ai:changes-requested")
    clear_target_after_squash(root, env, git)
    work = root / ".claude/worktrees/pr-7"
    assert not (work.parent / ".tick-state/publication/fix-7.json").exists()
    assert label(root) == "ai:changes-requested" and not (root / "launches").exists()
    if change == "removed":
        history.pop()
    elif change == "edited":
        request.update(body="Different request", editor=request["author"],
                       lastEditedAt="2026-01-03T00:00:00Z", includesCreatedEdit=True)
    elif change == "other-source":
        request["id"] = "B"
    elif change == "dismissed":
        request["state"] = "DISMISSED"
    elif change == "revoked":
        config.write_text(settings)
    elif change == "newer":
        history.append(dict(request, id="B", body="Only check the timeout.", createdAt="2026-01-03T00:00:00Z"))
    save()
    run_tick(root, env, "pr:7")
    if change != "intact":
        assert label(root) == "ai:needs-human-decision", tick_log_text(root)
        assert not (root / "launches").exists() and not (root / "pushes.jsonl").exists()
        assert "approved request" in reports(root)[-1]
        # The answer to that notice is the explicit replacement. The review stays due.
        history[:] = [*reports(root), dict(source("C", body="Check the timeout and the exit status."),
                                           createdAt="2026-01-05T00:00:00Z")]
        save()
        run_tick(root, env, "pr:7")
    assert label(root) == "ai:fixing", tick_log_text(root)
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    assert {ref.split(":", 1)[1] for ref in marker["review_handoff"]["finding_refs"]} == {"C1", "F1"}
    assert marker["approved_input_sha256"] == pipeline.approved_input_identity(
        request if change == "intact" else history[-1])
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:reviewing", reports(root)
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("args", [("pr:7",), ("--only", "pr:7"), ()])
@pytest.mark.parametrize("change", ["missing-review", "damaged", "intact", "later-review"])
def test_failed_ready_label_cannot_replace_the_saved_inputs(branches, report, args, change):
    root, env, git, advance = branches
    head, base = env["LOOP_TEST_SHA"], env["LOOP_TEST_BASE"]
    ready = dict(report, verdict="ready_for_human", findings=[])
    older = review_at(ready, base, head, "main")
    newer = review_at(dict(ready, findings=[dict(report["findings"][0], severity="minor")]), base, head, "main")
    request = [] if change == "missing-review" else ["Also check the timeout."]
    (root / "reports.json").write_text(json.dumps([older, newer, *request]))
    (root / "label").write_text("ai:ready-for-human")
    advance()
    (root / "fail-label").touch()
    run_tick(root, env, *args)
    record = root / ".claude/worktrees/.tick-state/publication/conflict-7.json"
    saved = record.read_bytes()
    assert label(root) == "ai:ready-for-human" and not (root / "launches").exists()
    (root / "fail-label").unlink()
    history = [older, newer, *request]
    if change == "missing-review":
        history = [older]
    elif change == "damaged":
        history.pop()
        record.write_text("{")
        saved = record.read_bytes()
    elif change == "later-review":
        history.append(review_at(dict(ready, reasoning="A later review."), base, head, "main"))
    (root / "reports.json").write_text(json.dumps(history))
    run_tick(root, env, *args)
    if change in ("missing-review", "damaged"):
        for _ in range(2):
            assert label(root) == "ai:needs-human-decision", tick_log_text(root)
            assert not (root / "launches").exists() and not (root / "pushes.jsonl").exists()
            # The record must survive for the human decision. Only the notice can join it.
            kept = record.read_bytes()
            assert kept == saved if change == "damaged" else (
                json.loads(kept)["review"] == json.loads(saved)["review"])
            run_tick(root, env, *args)
        assert "Run a new review" in reports(root)[-1] and len(reports(root)) == len(history) + 1
        if args != ("pr:7",):
            return
        # A new review retires either record and starts one repair.
        (root / "label").write_text("ai:implemented")
        run_tick(root, env, "pr:7")
        wait_for_artifact(root / ".claude/worktrees/pr-7/completion.json")
        run_tick(root, env, "pr:7")
        assert launched_refs(root) == {"merge:1"}
        return
    assert launched_refs(root) == ({"C1", "F1", "merge:1"} if change == "intact" else {"merge:1"})
    run_tick(root, env, *args)
    assert label(root) == "ai:reviewing", reports(root)
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("change", [
    "withdraw", "edit", "missing-review", "damaged", "intact", "review-only",
    "request-only", "empty", "later-review",
])
def test_clean_ready_retry_uses_the_confirmed_record(branches, report, change):
    root, env, git, advance = branches
    head, base = env["LOOP_TEST_SHA"], env["LOOP_TEST_BASE"]
    ready = dict(report, verdict="ready_for_human", findings=[])
    minor = dict(ready, findings=[dict(report["findings"][0], severity="minor")])
    review = review_at(ready if change in ("empty", "request-only") else minor, base, head, "main")
    inputs = [review]
    if change not in ("empty", "review-only"):
        inputs.append("Also check the timeout.")
    history = root / "reports.json"
    history.write_text(json.dumps(inputs))
    (root / "label").write_text("ai:ready-for-human")
    advance()
    (root / "fail-label").touch()
    run_tick(root, env, "pr:7")
    record = root / ".claude/worktrees/.tick-state/publication/conflict-7.json"
    assert json.loads(record.read_text())["confirmed"] and label(root) == "ai:ready-for-human"
    (root / "fail-label").unlink()
    git("revert", "--no-edit", "HEAD")
    advance(False)
    if change == "withdraw":
        inputs.pop()
    elif change == "edit":
        inputs[-1] = "A different request."
    elif change == "missing-review":
        inputs.pop(0)
    elif change == "damaged":
        record.write_text("{")
    elif change == "later-review":
        inputs.append(review_at(dict(ready, reasoning="Later review."), base, head, "main"))
    history.write_text(json.dumps(inputs))
    edits = workflow_edits(root)
    result = run_tick(root, env, "pr:7")
    if change in ("withdraw", "edit", "missing-review", "damaged"):
        held_without_side_effects(root, env)
        assert len(reports(root)) == len(inputs) + 1 and record.exists()
        reason = "Run a new review" if change in ("missing-review", "damaged") else "missing or changed"
        assert reason in reports(root)[-1]
    elif change in ("empty", "later-review", "review-only"):
        # A ready verdict with only a minor observation still authorizes
        # approval. No label edit or engine is needed when the paths clear.
        assert "stop=true" in result.stderr and label(root) == "ai:ready-for-human"
        assert reports(root) == inputs and not (root / "launches").exists()
        assert workflow_edits(root) == edits
        run_tick(root, env, "pr:7")
        assert workflow_edits(root) == edits and reports(root) == inputs
    else:
        expected = {"C1"} if change == "request-only" else {"C1", "F1"}
        assert launched_refs(root) == expected
        run_tick(root, env, "pr:7")
        assert label(root) == "ai:reviewing"
        assert len((root / "pushes.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("event", [
    "missing-review", "lost-write", "interrupted", "unknown", "ready", "clean",
])
def test_resume_the_comparison_before_accepting_a_clean_retry(branches, report, event):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    history = root / "reports.json"
    original = review_at(report, env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"], "main")
    request = "Also check the timeout."
    history.write_text(json.dumps([original, request]))
    (root / "label").write_text("ai:changes-requested")
    compared = advance(event != "clean")
    if event == "missing-review":
        stopped = tick_with(root, env, """
def interrupted(*args):
    os.kill(os.getpid(), signal.SIGKILL)
tick._check_fixer_target = interrupted
""")
        assert stopped.returncode == -signal.SIGKILL
        history.write_text(json.dumps([request]))
        run_tick(root, env, "pr:7")
        assert label(root) == "ai:needs-human-decision" and "review" in reports(root)[-1]
        history.write_text(json.dumps([*reports(root), "Check the exit status."]))
    else:
        if event == "lost-write":
            failed = tick_with(root, env, """
write = tick.publication.write
def deny_confirmation(path, data):
    if path.name == "conflict-7.json" and data.get("confirmed"):
        raise OSError("confirmation failed")
    write(path, data)
tick.publication.write = deny_confirmation
""")
            assert failed.returncode == 0, failed.stderr
        else:
            stopped = tick_with(root, env, """
compare = tick._merge_paths
def interrupted(*args, **kwargs):
    compare(*args, **kwargs)
    os.kill(os.getpid(), signal.SIGKILL)
tick._merge_paths = interrupted
""")
            assert stopped.returncode == -signal.SIGKILL
        assert label(root) == "ai:changes-requested" and not (root / "launches").exists()
        history.write_text(json.dumps([original]))
    if event == "ready":
        (root / "label").write_text("ai:ready-for-human")
    if event != "clean":
        git("revert", "--no-edit", "HEAD")
    advance(False)
    if event == "unknown":
        failed = tick_with(root, env, f"""
compare = tick._merge_paths
def unavailable(cwd, base, *args, **kwargs):
    if base == {compared!r}:
        raise ValueError("unavailable old comparison")
    return compare(cwd, base, *args, **kwargs)
tick._merge_paths = unavailable
""")
        assert failed.returncode == 0, failed.stderr
        assert not (root / "launches").exists() and label(root) == "ai:changes-requested"
        assert "unavailable old comparison" in tick_log_text(root)
    run_tick(root, env, "pr:7")
    if event == "clean":
        assert launched_refs(root) == {"F1"}
        return
    held_without_side_effects(root, env)
    assert "missing" in reports(root)[-1] and not (work / "dispatch.json").exists()


@pytest.mark.parametrize("fail_write", [False, True])
def test_answer_after_first_confirmation_refused_keeps_the_review(branches, report, fail_write):
    root, env, git, advance = branches
    original = review_at(report, env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"], "main")
    history = root / "reports.json"
    history.write_text(json.dumps([original, "Also check the timeout."]))
    (root / "label").write_text("ai:changes-requested")
    advance()
    stopped = tick_with(root, env, """
def interrupted(*args):
    os.kill(os.getpid(), signal.SIGKILL)
tick._check_fixer_target = interrupted
""")
    assert stopped.returncode == -signal.SIGKILL
    record = root / ".claude/worktrees/.tick-state/publication/conflict-7.json"
    selected = json.loads(record.read_text())
    assert not selected["confirmed"] and selected["request"]
    history.write_text(json.dumps([original]))
    if fail_write:
        denied = tick_with(root, env, """
write = tick.publication.write
def deny_confirmation(path, data):
    if path.name == "conflict-7.json" and data.get("confirmed"):
        raise OSError("confirmation failed")
    write(path, data)
tick.publication.write = deny_confirmation
""")
        assert denied.returncode == 0, denied.stderr
        assert label(root) == "ai:changes-requested" and reports(root) == [original]
        assert json.loads(record.read_text()) == {
            **selected, "comparison": [env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"]],
        }
        assert not (root / "launches").exists()
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:needs-human-decision" and "missing" in reports(root)[-1]
    saved = json.loads(record.read_text())
    assert saved["confirmed"] and saved["notice"]
    assert all(saved[key] == selected[key] for key in ("review", "request"))
    git("revert", "--no-edit", "HEAD")
    advance(False)
    history.write_text(json.dumps([*reports(root), "Check the exit status."]))
    run_tick(root, env, "pr:7")
    assert launched_refs(root) == {"C1", "F1"}
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:reviewing"
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("withdrawn", ["request", "review", ""])
@pytest.mark.parametrize("stop,clear", [
    ("release", True), ("unconfirmed-release", False), ("preparation", False),
    ("squash", True), ("squash-no-scratch", True),
])
def test_stopped_conflict_recovery_keeps_both_inputs(branches, report, stop, clear, withdrawn):
    """Kill the controller between the selection of the inputs and the launch receipt."""
    root, env, git, advance = branches
    original = review_at(report, env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"], "main")
    request = "Also check the timeout."
    history = [original, request]
    owner = root / ".claude/worktrees/.tick-state/publication/pr-7.json"
    (root / "reports.json").write_text(json.dumps(history))
    (root / "label").write_text("ai:changes-requested")
    fault = """
check = tick._check_fixer_target
def stop(*args):
    os.kill(os.getpid(), signal.SIGKILL)
tick._check_fixer_target = stop"""
    if "release" in stop:
        # A rewrite hold, with the conflict found before it or only after it.
        (root / "reports.json").write_text(json.dumps([original]))
        if stop == "release":
            (root / "label").write_text("ai:ready-for-human")
            advance()
        grant = owner.read_bytes()
        owner.unlink()
        run_tick(root, env, "pr:7")
        assert label(root) == "ai:needs-human-decision" and "No rewrite permission" in reports(root)[-1]
        owner.write_bytes(grant)
        if stop != "release":
            advance()
        history = [*reports(root), request]
        (root / "reports.json").write_text(json.dumps(history))
        fault = """
relabel = tick.relabel
def stop(*args, **kwargs):
    relabel(*args, **kwargs)
    os.kill(os.getpid(), signal.SIGKILL)
tick.relabel = stop"""
    else:
        advance()
    if clear and "release" in stop:
        git("revert", "--no-edit", "HEAD")
        advance(False)
    if "squash" in stop:
        fault = """
stage = tick._stage_fixer
def stop(*args):
    assert stage(*args)[1]["paths"] == ["worker"]
    os.kill(os.getpid(), signal.SIGKILL)
tick._stage_fixer = stop"""
    assert tick_with(root, env, fault).returncode < 0
    assert label(root) == "ai:changes-requested" and not (root / "launches").exists()
    if stop == "squash-no-scratch":
        cleanup(root, env, git)
    if clear and "squash" in stop:
        git("revert", "--no-edit", "HEAD")
        advance(False)
    if withdrawn:
        history.remove(request if withdrawn == "request" else original)
    (root / "reports.json").write_text(json.dumps(history))
    run_tick(root, env, "pr:7")
    if withdrawn:
        held_without_side_effects(root, env)
        if withdrawn == "review":
            return
        # One fresh answer to that notice replaces the request. The review stays due.
        (root / "reports.json").write_text(json.dumps([*reports(root), "Check the exit status."]))
        run_tick(root, env, "pr:7")
    assert launched_refs(root) == {"C1", "F1"} | (set() if clear else {"merge:1"})
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:reviewing", reports(root)
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("withdrawn", [True, False])
def test_answer_to_a_failed_codex_launch_survives_the_release(branches, report, withdrawn):
    """Only the unstarted receipt carries the conflict when the answer arrives."""
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text("ai:changes-requested")
    run_tick(root, dict(env, BLOCK_PROMPT="1"), "--fix-engine", "codex", "pr:7")
    assert label(root) == "ai:needs-human-decision" and "Codex launch setup failed" in reports(root)[-1]
    history = reports(root)
    (root / "reports.json").write_text(json.dumps([*history, "Also check the timeout."]))
    assert tick_with(root, env, """
relabel = tick.relabel
def stop(*args, **kwargs):
    relabel(*args, **kwargs)
    os.kill(os.getpid(), signal.SIGKILL)
tick.relabel = stop""").returncode < 0
    assert label(root) == "ai:changes-requested"
    if withdrawn:
        (root / "reports.json").write_text(json.dumps(history))
        run_tick(root, env, "pr:7")
        held_without_side_effects(root, env)
        (root / "reports.json").write_text(json.dumps([*reports(root), "Check the exit status."]))
    run_tick(root, env, "pr:7")
    assert launched_refs(root) == {"C1", "F1", "merge:1"}


@pytest.mark.parametrize("fault", ["grant", "fetch"])
def test_setup_notice_before_the_squash_cannot_drop_a_request(branches, report, fault):
    """The refusal comes before Git can report the conflict, but it still consumes the request."""
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([original, "Also check the timeout."]))
    (root / "label").write_text("ai:changes-requested")
    owner = root / ".claude/worktrees/.tick-state/publication/pr-7.json"
    grant = owner.read_bytes()
    if fault == "grant":
        owner.unlink()
    run_tick(root, dict(env, FAIL_FETCH="fix" if fault == "fetch" else ""), "pr:7")
    assert label(root) == "ai:needs-human-decision" and len(reports(root)) == 3
    owner.write_bytes(grant)
    (root / "label").write_text("ai:changes-requested")
    run_tick(root, env, "pr:7")
    held_without_side_effects(root, env)
    assert "approved request" in reports(root)[-1]


@pytest.mark.parametrize("stop", ["preparation", "release", "notice"])
def test_ordinary_fix_can_change_its_request_before_launch(branches, report, stop):
    """Without a conflict, a saved selection does not add a hold."""
    root, env, git, advance = branches
    original = review_at(report, advance(False), env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([original, "Also check the timeout."]))
    (root / "label").write_text("ai:changes-requested")
    owner = root / ".claude/worktrees/.tick-state/publication/pr-7.json"
    grant = owner.read_bytes()
    if stop == "preparation":
        assert tick_with(root, env, """
def stop(*args):
    os.kill(os.getpid(), signal.SIGKILL)
tick._check_fixer_target = stop""").returncode < 0
        (root / "reports.json").write_text(json.dumps([original]))
    else:
        owner.unlink()
        run_tick(root, env, "pr:7")
        assert label(root) == "ai:needs-human-decision"
        owner.write_bytes(grant)
        if stop == "notice":
            (root / "label").write_text("ai:changes-requested")
        else:
            history = reports(root)
            (root / "reports.json").write_text(json.dumps([*history, "Check the exit status."]))
            assert tick_with(root, env, """
relabel = tick.relabel
def stop(*args, **kwargs):
    relabel(*args, **kwargs)
    os.kill(os.getpid(), signal.SIGKILL)
tick.relabel = stop""").returncode < 0
            (root / "reports.json").write_text(json.dumps(history))
    run_tick(root, env, "pr:7")
    assert launched_refs(root) == {"F1"}
    assert not (root / ".claude/worktrees/.tick-state/publication/conflict-7.json").exists()


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("boundary", ["push", "before-response", "after-response"])
def test_new_request_stops_a_conflict_publication(branches, report, existing, boundary):
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    history = [original, "Also check the timeout."] if existing else [original]
    path = root / "reports.json"
    path.write_text(json.dumps(history))
    (root / "label").write_text("ai:changes-requested")
    if boundary != "push":
        clear_target_after_squash(root, env, git)
    run_tick(root, dict(env, RESOLUTION="repair" if boundary == "push" else "no-change"), "pr:7")
    assert launched_refs(root) == {"F1"} | ({"C1"} if existing else set()) | ({"merge:1"} if boundary == "push" else set())
    (root / "target-items.json").write_text(json.dumps({"pr:9": dict(scope_pr(env, 9, None), state="CLOSED")}))
    name = {"push": "publication.Publisher._policy", "before-response": "publication.Publisher.unchanged",
            "after-response": "_post_harvest_comment"}[boundary]
    result = tick_with(root, env, f"""
import json
path = {str(path)!r}
original = tick.{name}
def introduce(*args, **kwargs):
    result = original(*args, **kwargs)
    with open(path) as stream:
        entries = json.load(stream)
    if "Now check the exit code." not in entries:
        with open(path, "w") as stream:
            json.dump(entries + ["Now check the exit code."], stream)
    return result
tick.{name} = introduce""", only="pr:9")
    assert result.returncode == 0, result.stderr
    assert "Now check the exit code." in reports(root)
    for _ in range(2):
        assert not (root / "pushes.jsonl").exists() and "ai:revised" not in workflow_edits(root)
        run_tick(root, env, "--only", "pr:9")
    assert label(root) == "ai:needs-human-decision", reports(root)
    assert not (root / "pushes.jsonl").exists() and "ai:revised" not in workflow_edits(root)


@pytest.mark.parametrize("existing", [True, False])
def test_request_arriving_while_staging_cannot_be_ignored(branches, report, existing):
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    history = [original, "Also check the timeout."] if existing else [original]
    path = root / "reports.json"
    path.write_text(json.dumps(history))
    (root / "label").write_text("ai:changes-requested")
    updated = history + ["Instead check only the exit status."]
    result = tick_with(root, env, f"""
stage = tick._stage_fixer
def staged(*args):
    result = stage(*args)
    with open({str(path)!r}, "w") as stream:
        stream.write({json.dumps(updated)!r})
    return result
tick._stage_fixer = staged""")
    assert result.returncode == 0, result.stderr
    if label(root) == "ai:fixing":
        wait_for_engine_result(root / ".claude/worktrees/pr-7")
    run_tick(root, env, "pr:7")
    if existing:
        held_without_side_effects(root, env)
        assert "missing or changed" in reports(root)[-1]
    else:
        assert launched_refs(root) == {"C1", "F1", "merge:1"}
        assert updated[-1] in (root / ".claude/worktrees/pr-7/prompt.txt").read_text()
        run_tick(root, env, "pr:7")
        assert label(root) == "ai:reviewing"
        assert len((root / "pushes.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("stop,withdraw", [
    ("save", True), ("save", False), ("crash", True), ("confirm", True),
])
def test_first_ready_save_failure_survives_a_clean_target(branches, report, stop, withdraw):
    root, env, git, advance = branches
    minor = dict(report, verdict="ready_for_human", findings=[dict(report["findings"][0], severity="minor")])
    review = review_at(minor, env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([review, "Also check the timeout."]))
    (root / "label").write_text("ai:ready-for-human")
    advance()
    if stop == "crash":
        result = tick_with(root, env, """
compare = tick._merge_paths
def interrupted(*args, **kwargs):
    assert compare(*args, **kwargs)
    os.kill(os.getpid(), signal.SIGKILL)
tick._merge_paths = interrupted""")
        assert result.returncode == -signal.SIGKILL
    else:
        result = tick_with(root, env, """
def interrupted(root, number, reviews, request, **kwargs):
    assert request['body'] == 'Also check the timeout.'
    raise OSError("first ready selection interrupted")
tick.publication.record_conflict = interrupted""" if stop == "save" else """
write = tick.publication.write
def interrupted(path, data):
    if path.name == "conflict-7.json" and data.get("confirmed"):
        raise OSError("first ready selection interrupted")
    write(path, data)
tick.publication.write = interrupted""")
        assert result.returncode == 0, result.stderr
        assert "first ready selection interrupted" in tick_log_text(root)
    assert label(root) == "ai:ready-for-human" and not (root / "launches").exists()
    git("revert", "--no-edit", "HEAD")
    advance(False)
    if withdraw:
        (root / "reports.json").write_text(json.dumps([review]))
    run_tick(root, env, "pr:7")
    if withdraw:
        held_without_side_effects(root, env)
        assert "missing or changed" in reports(root)[-1]
    else:
        assert launched_refs(root) == {"F1", "C1"}


@pytest.mark.parametrize("failure", ["history", "pickup"])
@pytest.mark.parametrize("scenario", ["clean", "conflict", "recovery"])
def test_ready_without_fixer_evidence_settles_only_an_ordinary_clean_pair(branches, report, failure, scenario):
    root, env, git, advance = branches
    ready = "ai:ready-for-human"
    review = review_at(dict(report, verdict="ready_for_human", findings=[]),
                       env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([review, "Keep this request."]))
    (root / "label").write_text(ready)
    advance(scenario != "clean")
    if scenario == "recovery":
        (root / "fail-label").touch()
        run_tick(root, env, "pr:7")
        (root / "fail-label").unlink()
        git("revert", "--no-edit", "HEAD")
        advance(False)
    edits = workflow_edits(root) if scenario == "recovery" else []
    result = tick_with(root, env, """
tick._read_comment_history = lambda *args, **kwargs: None""" if failure == "history" else """
def unavailable(*args):
    raise ValueError("unavailable label history")
tick._read_pr_pickup = unavailable""")
    assert result.returncode == 0, result.stderr
    expected = "stop=true" if scenario == "clean" else "stop=false"
    assert expected in result.stderr, result.stderr
    assert label(root) == ready and not (root / "launches").exists()
    assert workflow_edits(root) == edits and not (root / "pushes.jsonl").exists()
    if scenario != "clean":
        run_tick(root, env, "pr:7")
        refs = {"C1", "merge:1"} if scenario == "conflict" else {"C1"}
        assert launched_refs(root) == refs


def test_clean_ready_from_another_actor_needs_no_fixer_permission(branches):
    root, env, _, _ = branches
    ready = "ai:ready-for-human"
    (root / "label").write_text(ready)
    event = dict(__typename="LabeledEvent", id="LE0", createdAt="2026-12-01T10:00:00Z",
                 actor=dict(__typename="User", login="another"), label=dict(name=ready))
    (root / "label-events.json").write_text(json.dumps([event]))
    result = run_tick(root, env, "pr:7")
    assert "stop=true" in result.stderr, result.stderr
    assert label(root) == ready and not (root / "launches").exists()
    assert not workflow_edits(root)


def test_interrupted_clean_ready_comparison_can_end_before_a_later_conflict(branches, report):
    root, env, git, advance = branches
    ready = dict(report, verdict="ready_for_human", findings=[])
    review = review_at(ready, env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([review, "A request on a clean PR."]))
    (root / "label").write_text("ai:ready-for-human")
    result = tick_with(root, env, """
compare = tick._merge_paths
def interrupted(*args, **kwargs):
    assert not compare(*args, **kwargs)
    os.kill(os.getpid(), signal.SIGKILL)
tick._merge_paths = interrupted""")
    assert result.returncode == -signal.SIGKILL
    (root / "reports.json").write_text(json.dumps([review]))
    advance()
    run_tick(root, env, "pr:7")
    assert launched_refs(root) == {"merge:1"}


def test_settled_empty_conflict_cannot_reopen_for_a_later_comment(branches, report):
    root, env, git, advance = branches
    ready = dict(report, verdict="ready_for_human", findings=[])
    review = review_at(ready, env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([review]))
    (root / "label").write_text("ai:ready-for-human")
    advance()
    (root / "fail-label").touch()
    run_tick(root, env, "pr:7")
    record = root / ".claude/worktrees/.tick-state/publication/conflict-7.json"
    assert json.loads(record.read_text())["confirmed"] and label(root) == "ai:ready-for-human"
    (root / "fail-label").unlink()
    git("revert", "--no-edit", "HEAD")
    advance(False)
    assert "stop=true" in run_tick(root, env, "pr:7").stderr
    requested = [review, "Also check the timeout."]
    (root / "reports.json").write_text(json.dumps(requested))
    for _ in range(3):
        run_tick(root, env, "pr:7")
        assert label(root) == "ai:ready-for-human" and reports(root) == requested
        assert not (root / "launches").exists() and not (root / "pushes.jsonl").exists()



@pytest.mark.parametrize("withdrawn", ["request", "review", "unreadable"])
def test_input_withdrawn_during_staging_stops_the_launch(branches, report, withdrawn):
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    history = [original, "Also check the timeout."]
    (root / "reports.json").write_text(json.dumps(history))
    (root / "label").write_text("ai:changes-requested")
    kept = history[:1] if withdrawn == "request" else history[1:]
    change = (f"open({str(root / 'reports.json')!r}, 'w').write({json.dumps(kept)!r})" if withdrawn != "unreadable"
              else "tick._read_comment_history = lambda *args, **kwargs: None")
    result = tick_with(root, env, f"""
stage = tick._stage_fixer
def staged(*args):
    result = stage(*args)
    {change}
    return result
tick._stage_fixer = staged""")
    assert result.returncode == 0, result.stderr
    assert not (root / "launches").exists() and label(root) == "ai:changes-requested"
    assert not (root / ".claude/worktrees/pr-7").exists()
    run_tick(root, env, "pr:7")
    if withdrawn == "unreadable":
        assert launched_refs(root) == {"C1", "F1", "merge:1"}
    else:
        held_without_side_effects(root, env)


@pytest.mark.parametrize("change", ["repair", "no-change"])
@pytest.mark.parametrize("withdrawn", ["request", "review", "unreadable", ""])
def test_input_withdrawn_at_the_last_step_stops_the_handoff(branches, report, change, withdrawn):
    """Withdraw after the final policy check before a push, or after the no-change response."""
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    history = [original, "Also check the timeout."]
    (root / "reports.json").write_text(json.dumps(history))
    (root / "label").write_text("ai:changes-requested")
    if change == "no-change":  # Only a cleared conflict permits a no-change result.
        clear_target_after_squash(root, env, git)
    run_tick(root, dict(env, RESOLUTION=change), "pr:7")
    assert launched_refs(root) == {"C1", "F1"} | ({"merge:1"} if change == "repair" else set())
    (root / "target-items.json").write_text(json.dumps({"pr:9": {"number": 9, "state": "CLOSED", "labels": []}}))
    body = {"request": history[1], "review": original}.get(withdrawn, "")
    boundary = "publication.Publisher._policy" if change == "repair" else "_post_harvest_comment"
    result = tick_with(root, env, f"""
import json
path = {str(root / 'reports.json')!r}
read, check = tick._read_comment_history, tick.{boundary}
def withdraw(*args, **kwargs):
    result = check(*args, **kwargs)
    entries = [entry for entry in json.load(open(path)) if entry != {body!r}]
    with open(path, "w") as stream:
        json.dump(entries, stream)
    if {withdrawn!r} == "unreadable":
        tick._read_comment_history = lambda *a, **k: None
    return result
tick.{boundary} = withdraw""", only="pr:9")
    assert result.returncode == 0, result.stderr
    if withdrawn:
        assert not (root / "pushes.jsonl").exists() and label(root) != "ai:revised", reports(root)
    run_tick(root, env, "--only", "pr:9")
    if withdrawn in ("request", "review"):
        for _ in range(2):
            assert label(root) == "ai:needs-human-decision", reports(root)
            assert not (root / "pushes.jsonl").exists()
            run_tick(root, env, "--only", "pr:9")
        assert "missing" in reports(root)[-1] and "ai:revised" not in workflow_edits(root)
        return
    assert label(root) == "ai:revised", reports(root)
    assert (root / "pushes.jsonl").exists() == (change == "repair")


def test_unposted_review_cannot_retire_the_saved_inputs(branches, report):
    """A new verdict replaces earlier inputs only once GitHub has it."""
    root, env, git, advance = branches
    record = root / ".claude/worktrees/.tick-state/publication/conflict-7.json"
    advance()
    run_tick(root, env, "pr:7")
    wait_for_artifact(root / ".claude/worktrees/pr-7/completion.json")
    saved = {"review": "a" * 64, "request": {"source": "b" * 64, "body_sha256": "c" * 64},
             "notice": "", "confirmed": True}
    publication.write(record, saved)
    result = tick_with(root, env, """
def lost(*args, **kwargs):
    raise subprocess.CalledProcessError(1, "gh")
tick._post_review_comment = lost""")
    assert result.returncode == 0, result.stderr
    assert label(root) == "ai:reviewing" and json.loads(record.read_text()) == saved
    run_tick(root, env, "pr:7")
    assert launched_refs(root) == {"merge:1"}


@pytest.mark.parametrize("initial", ["ai:ready-for-human", "ai:changes-requested"])
def test_unsaved_conflict_inputs_retain_the_label(branches, report, initial):
    root, env, git, advance = branches
    original = review_at(report, env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"], "main")
    history = [original, "Also check the timeout."]
    (root / "reports.json").write_text(json.dumps(history))
    (root / "label").write_text(initial)
    advance()
    result = tick_with(root, env, '''
def full(*args, **kwargs):
    raise OSError("No space left on device")
tick.publication.record_conflict = full''')
    assert result.returncode == 0, result.stderr
    assert label(root) == initial and reports(root) == history and not (root / "launches").exists()
    assert "No space left on device" in tick_log_text(root)
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:fixing", tick_log_text(root)
    wait_for_engine_result(root / ".claude/worktrees/pr-7")


def test_request_joining_a_clean_retry_survives_a_second_interruption(branches, report):
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text("ai:changes-requested")
    clear_target_after_squash(root, env, git)
    # The request arrives after the conflict was saved. The clean retry
    # selects it, then also stops before a receipt.
    (root / "reports.json").write_text(json.dumps([original, "Also check the timeout."]))
    result = tick_with(root, env, "tick._pr_launch_allowed = lambda *a, **k: False")
    assert result.returncode == 0, result.stderr
    assert label(root) == "ai:changes-requested" and not (root / "launches").exists()
    cleanup(root, env, git)
    (root / "reports.json").write_text(json.dumps([original]))
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:needs-human-decision", tick_log_text(root)
    assert not (root / "launches").exists() and not (root / "pushes.jsonl").exists()


@pytest.mark.parametrize("initial", ["ai:ready-for-human", "ai:changes-requested"])
@pytest.mark.parametrize("answer", [True, False])
def test_setup_hold_cannot_drop_the_request_it_consumed(branches, report, initial, answer):
    root, env, git, advance = branches
    original = review_at(report, env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([original, "Also check the timeout."]))
    (root / "label").write_text(initial)
    advance()
    owner = root / ".claude/worktrees/.tick-state/publication/pr-7.json"
    grant = owner.read_bytes()
    if initial == "ai:changes-requested":
        clear_target_after_squash(root, env, git)  # Save the conflict before losing the grant.
        owner.unlink()
        run_tick(root, env, "pr:7")
    else:
        owner.unlink()
        run_tick(root, env, "pr:7")
        git("revert", "--no-edit", "HEAD")
        advance(False)
    assert label(root) == "ai:needs-human-decision" and "No rewrite permission" in reports(root)[-1]
    owner.write_bytes(grant)
    if answer:
        (root / "reports.json").write_text(json.dumps([*reports(root), "Check the timeout after adoption."]))
    else:
        (root / "label").write_text("ai:changes-requested")
    run_tick(root, env, "pr:7")
    if not answer:
        assert label(root) == "ai:needs-human-decision" and not (root / "launches").exists()
        assert "approved request" in reports(root)[-1]
        return
    assert label(root) == "ai:fixing", tick_log_text(root)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    assert {ref.split(":", 1)[1] for ref in marker["review_handoff"]["finding_refs"]} == {"C1", "F1"}
    assert "Check the timeout after adoption." in (work / "prompt.txt").read_text()


@pytest.mark.parametrize("withdrawn", [True, False])
def test_answer_to_a_fixer_question_replaces_the_request_until_launch(branches, report, withdrawn):
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([original, "Also check the timeout."]))
    (root / "label").write_text("ai:changes-requested")
    work = root / ".claude/worktrees/pr-7"
    run_tick(root, dict(env, RESOLUTION="ambiguous"), "pr:7")
    wait_for_engine_result(work)
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:needs-human-decision"
    question = reports(root)
    answer = "Keep the process check with the timeout."
    (root / "reports.json").write_text(json.dumps([*question, answer]))
    clear_target_after_squash(root, env, git)
    assert label(root) == "ai:changes-requested" and (root / "launches").read_text() == "fix\n"
    if withdrawn:
        (root / "reports.json").write_text(json.dumps(question))
    run_tick(root, env, "pr:7")
    if withdrawn:
        assert label(root) == "ai:needs-human-decision" and (root / "launches").read_text() == "fix\n"
        return
    assert label(root) == "ai:fixing", tick_log_text(root)
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    assert {ref.split(":", 1)[1] for ref in marker["review_handoff"]["finding_refs"]} == {"C1", "F1"}
    assert answer in (work / "prompt.txt").read_text()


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
        tick._current_review(tick._ConflictRefusal(
            7, pipeline.LABEL_CHANGES_REQUESTED, "main", base, "fix", head, comments,
        ), ())


@pytest.mark.parametrize("retarget", [False, True])
def test_newer_stale_verdict_does_not_replace_the_review_pinned_by_a_conflict_fix(branches, report, retarget):
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([original, "Keep the process check."]))
    (root / "label").write_text("ai:changes-requested")
    work = root / ".claude/worktrees/pr-7"
    run_tick(root, env, "pr:7")
    wait_for_engine_result(work)
    handoff = json.loads((work / "dispatch.json").read_text())["review_handoff"]
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    (root / "fail-label").touch()
    run_tick(root, env, "pr:7")
    assert len(reports(root)) == 4 and label(root) == "ai:reviewing"
    (root / "fail-label").unlink()
    (root / "reviewer-argv.json").unlink()
    posted = reports(root)
    if retarget:
        # A retarget invalidates the posted verdict. Return to the conflict
        # fix's original branch before the next reviewer picks it up.
        git("push", env["LOOP_TEST_REMOTE"], "main:release")
        moved = dict(env, LOOP_TEST_POST_PUSH_PR=json.dumps({"baseRefName": "release"}))
        harvest_without_dispatch(root, moved)
        assert label(root) == "ai:revised"
    advance(False)
    run_tick(root, env, "pr:7")
    assert reports(root) == posted
    if not retarget:
        assert label(root) == "ai:ready-for-human"
        assert not (root / "reviewer-argv.json").exists()
        assert (root / "launches").read_text() == "fix\n"
        return
    assert label(root) == "ai:reviewing" and workflow_edits(root)[-2:] == ["ai:revised", "ai:reviewing"]
    wait_for_artifact(work / "completion.json")
    prompt = next(arg for arg in json.loads((root / "reviewer-argv.json").read_text()) if "Review PR #7" in arg)
    snapshot = prompt.split("Controller finding snapshot for that exact report:\n", 1)[1].splitlines()[0]
    assert original in prompt and json.loads(snapshot) == handoff
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:ready-for-human"
    assert (root / "launches").read_text() == "fix\n"


@pytest.mark.parametrize("approved", [False, True])
def test_review_without_local_receipt_requires_complete_conflict_context(branches, report, approved):
    root, env, git, advance = branches
    if not approved:
        report.update(verdict="ready_for_human", findings=[])
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    history = [original, "Keep the process check."] if approved else [original]
    (root / "reports.json").write_text(json.dumps(history))
    (root / "label").write_text("ai:changes-requested")
    work = root / ".claude/worktrees/pr-7"
    run_tick(root, env, "pr:7")
    wait_for_engine_result(work)
    handoff = json.loads((work / "dispatch.json").read_text())["review_handoff"]
    # Harvest globally but defer the review to a different checkout.
    (root / "target-items.json").write_text(json.dumps({"pr:9": {"number": 9, "state": "CLOSED", "labels": []}}))
    run_tick(root, env, "--only", "pr:9")
    assert label(root) == "ai:revised" and not (work / "dispatch.json").exists()
    (work.parent / ".tick-state/publication/fix-7.json").unlink()
    (work.parent / ".tick-state/publication/pr-7.json").unlink()
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:reviewing"
    wait_for_artifact(work / "completion.json")
    prompt = next(arg for arg in json.loads((root / "reviewer-argv.json").read_text()) if "Review PR #7" in arg)
    snapshot = prompt.split("Controller finding snapshot for that exact report:\n", 1)[1].splitlines()[0]
    assert json.loads(snapshot) == handoff and original in prompt
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("initial", ["ai:ready-for-human", "ai:changes-requested"])
@pytest.mark.parametrize("source", ["stale-review", "approved-only"])
def test_conflict_setup_recovers_a_lost_post_response_once_per_episode(branches, report, initial, source):
    root, env, git, advance = branches
    old = env["LOOP_TEST_BASE"]
    advance()
    # The accepted notice consumes the sole approved request, so the second
    # tick has no input to select. It must still recognize that notice.
    message = (review_at(report, old, old, "main") if source == "stale-review"
               else "Preserve both the PID wait and the process check.")
    (root / "reports.json").write_text(json.dumps([message]))
    (root / "label").write_text(initial)
    run_tick(root, dict(env, LOSE_RESPONSE="1"), "pr:7")
    assert label(root) == initial and len(reports(root)) == 2
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:needs-human-decision"
    assert len(reports(root)) == 2 and not (root / "launches").exists()
    # The operator can start a distinct episode after the hold.
    (root / "label").write_text(initial)
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:needs-human-decision" and len(reports(root)) == 3
    assert reports(root)[1] != reports(root)[2] and not (root / "pushes.jsonl").exists()


@pytest.mark.parametrize("change", ["grant", "base", "cleared", "explanation"])
def test_ready_conflict_finishes_a_pending_hold_after_adoption(branches, report, change):
    root, env, git, advance = branches
    ready = dict(report, verdict="ready_for_human", findings=[])
    original = review_at(ready, env["LOOP_TEST_BASE"], env["LOOP_TEST_SHA"], "main")
    advance()
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text("ai:ready-for-human")
    owner = root / ".claude/worktrees/.tick-state/publication/pr-7.json"
    grant = owner.read_bytes()
    owner.unlink()
    run_tick(root, dict(env, LOSE_RESPONSE="1"), "pr:7")
    history = reports(root)
    assert label(root) == "ai:ready-for-human" and len(history) == 2
    assert "conflict-setup" in history[1] and "No rewrite permission" in history[1]
    # The operator grants rewrite permission while the hold is incomplete.
    # Adoption itself does not release a hold or start a new episode.
    owner.write_bytes(grant)
    if change == "base":
        advance(conflict=False)
    elif change == "cleared":
        git("revert", "--no-edit", "HEAD")
        advance(False)
    elif change == "explanation":
        history[1] += "This explanation no longer matches."
        (root / "reports.json").write_text(json.dumps(history))
    result = run_tick(root, env, "pr:7")
    if change == "grant":
        assert label(root) == "ai:needs-human-decision"
    else:
        assert label(root) == "ai:ready-for-human" and "stop=false" in result.stderr
    assert reports(root) == history
    assert not (root / "launches").exists() and not (root / "pushes.jsonl").exists()


@pytest.mark.parametrize("change", ["base", "explanation"])
def test_consumed_approval_cannot_apply_a_mismatched_conflict_hold(branches, change):
    root, env, git, advance = branches
    advance()
    (root / "reports.json").write_text(json.dumps(["Preserve both the PID wait and the process check."]))
    (root / "label").write_text("ai:changes-requested")
    run_tick(root, dict(env, LOSE_RESPONSE="1"), "pr:7")
    history = reports(root)
    assert len(history) == 2 and "conflict-setup" in history[1]
    if change == "base":
        advance(conflict=False)
    else:
        history[1] += "This explanation no longer matches."
        (root / "reports.json").write_text(json.dumps(history))
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:changes-requested" and reports(root) == history
    assert not (root / "launches").exists() and not (root / "pushes.jsonl").exists()
    assert "merge_check_retry" in tick_log_text(root)


@pytest.mark.parametrize("move", ["before-post", "after-post", "stable"])
def test_conflict_refusal_checks_the_base_before_each_write(tmp_path, monkeypatch, move):
    head, base = "a" * 40, ["b" * 40]
    ready = pipeline.LABEL_READY_FOR_HUMAN
    event = {"__typename": "LabeledEvent", "label": {"name": ready}, "createdAt": "2026-01-01T00:00:00Z",
             "actor": {"__typename": "User", "login": "test-owner"}}
    monkeypatch.setattr(tick, "WT_ROOT", str(tmp_path))
    monkeypatch.setattr(tick, "TRUSTED_REVIEW_AUTHOR", "test-owner")
    monkeypatch.setattr(tick, "_merge_pr", lambda *a: ("main", "fix", head))
    monkeypatch.setattr(tick, "_read_pr_pickup", lambda *a: ("OPEN", [ready], [event]))
    monkeypatch.setattr(tick, "_fetch", lambda *a: None)
    monkeypatch.setattr(tick, "git", lambda *a: base[0])
    monkeypatch.setattr(tick, "_check_merge", lambda *a, **k: ["worker"])
    writes = []

    def history(*args, **kwargs):
        if move == "before-post":
            base[0] = "d" * 40
        return []

    def post(*args, **kwargs):
        writes.append("post")
        if move == "after-post":
            base[0] = "d" * 40

    monkeypatch.setattr(tick, "_read_comment_history", history)
    monkeypatch.setattr(tick, "gh", post)
    monkeypatch.setattr(tick, "_relabel_with_context", lambda *a, **k: writes.append("label"))
    checked = tick._refresh_ready_queue(("pr", 7), None, [], None, ())
    assert writes == {"before-post": [], "after-post": ["post"], "stable": ["post", "label"]}[move]
    assert checked == ({} if move == "stable" else None)


@pytest.mark.parametrize("reply", ["absent", "fresh", "missing-escalation"])
def test_answer_after_completed_conflict_escalation_is_not_a_lost_launch(branches, report, reply):
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text("ai:changes-requested")
    work = root / ".claude/worktrees/pr-7"
    run_tick(root, dict(env, RESOLUTION="ambiguous"), "pr:7")
    wait_for_engine_result(work)
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:needs-human-decision" and not (root / "pushes.jsonl").exists()
    entry = work.parent / ".tick-state/publication/fix-7.json"
    first = json.loads(entry.read_text())
    assert first["status"] == "pending" and first["candidate"] == ""
    run_tick(root, env, "pr:7")
    assert (root / "launches").read_text() == "fix\n"
    history = reports(root)
    if reply == "missing-escalation":
        history.pop()
    if reply != "absent":
        history.append("Preserve both the PID wait and the process check.")
    (root / "reports.json").write_text(json.dumps(history))
    run_tick(root, env, "pr:7")
    if reply != "fresh":
        assert label(root) == "ai:needs-human-decision"
        assert json.loads(entry.read_text()) == first
        assert (root / "launches").read_text() == "fix\n"
        assert not (root / "pushes.jsonl").exists()
        return
    assert label(root) == "ai:fixing"
    wait_for_engine_result(work)
    next_marker = json.loads((work / "dispatch.json").read_text())
    assert next_marker["dispatch_id"] != first["dispatch"]["dispatch_id"]
    assert {ref.split(":", 1)[1] for ref in next_marker["review_handoff"]["finding_refs"]} == {"C1", "F1", "merge:1"}
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:reviewing"
    wait_for_artifact(work / "completion.json")
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:ready-for-human"
    assert (root / "launches").read_text() == "fix\nfix\n"
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("failure", ["comment-reply", "label"])
def test_failed_codex_conflict_launch_retries_only_the_hold(branches, report, failure):
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text("ai:changes-requested")
    fault = dict(env, BLOCK_PROMPT="1")
    if failure == "comment-reply":
        fault["LOSE_RESPONSE"] = "1"
    else:
        (root / "fail-label").touch()
    run_tick(root, fault, "--fix-engine", "codex", "pr:7")
    first = reports(root)
    assert len(first) == 2 and "Codex launch setup failed" in first[-1]
    assert label(root) == "ai:changes-requested"
    work = root / ".claude/worktrees/pr-7"
    assert not (work / "dispatch.json").exists()
    receipt = work.parent / ".tick-state/publication/fix-7.json"
    failed = json.loads(receipt.read_text())
    assert failed["status"] == "unstarted" and "index" in failed["dispatch"]["publication"]
    (root / "fail-label").unlink(missing_ok=True)
    run_tick(root, env, "pr:7")
    assert reports(root) == first and label(root) == "ai:needs-human-decision"
    assert json.loads(receipt.read_text()) == failed
    assert not (root / "launches").exists() and not (root / "pushes.jsonl").exists()


@pytest.mark.parametrize("change", [
    "fresh", "lost-reply", "lost-label", "missing-notice", "modified-notice", "other-dispatch", "pending", "base",
    "clean-base", "clean-pending",
])
def test_fresh_answer_after_unstarted_conflict_hold(branches, report, change):
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    request = "Keep the process check and wait for the launcher."
    (root / "reports.json").write_text(json.dumps([original, request]))
    (root / "label").write_text("ai:changes-requested")
    fault = dict(env, BLOCK_PROMPT="1")
    if change == "lost-reply":
        fault["LOSE_RESPONSE"] = "1"
    if change == "lost-label":
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        hook = 'if a[:2] == ["pr", "edit"] and (root / "fail-label").exists():'
        assert gh.read_text().count(hook) == 1
        gh.write_text(gh.read_text().replace(hook, hook + '''
    (root / "label").write_text(a[a.index("--add-label") + 1])
    (root / "fail-label").unlink()'''))
        (root / "fail-label").touch()
    run_tick(root, fault, "--fix-engine", "codex", "pr:7")
    work = root / ".claude/worktrees/pr-7"
    receipt = work.parent / ".tick-state/publication/fix-7.json"
    first = json.loads(receipt.read_text())
    assert first["status"] == "unstarted" and first["dispatch"]["engine"] == "codex"
    history = reports(root)
    if change == "lost-reply":
        assert label(root) == "ai:changes-requested"
        run_tick(root, env, "pr:7")
        assert reports(root) == history and json.loads(receipt.read_text()) == first
    assert label(root) == "ai:needs-human-decision" and "Codex launch setup failed" in history[-1]
    if change == "missing-notice":
        history.pop()
    elif change == "modified-notice":
        history[-1] += "This explanation no longer matches."
    elif change == "other-dispatch":
        first["dispatch"]["dispatch_id"] += "-other"
        publication.write(receipt, first)
    elif change in ("pending", "clean-pending"):
        publication.pin(str(work.parent), first["dispatch"])
        first = json.loads(receipt.read_text())
    if change in ("base", "clean-base", "clean-pending"):
        if change != "base":
            git("revert", "--no-edit", "HEAD")
        advance(conflict=False)
    # The approved answer has a new source ID even when its text is unchanged.
    (root / "reports.json").write_text(json.dumps([*history, request]))
    if change == "fresh":
        # Retry on the original Codex route with the launch problem repaired.
        # The other successful case changes to the Claude route.
        codex = Path(env["PATH"].split(os.pathsep)[0]) / "codex"
        reviewer = codex.read_text()
        codex.write_text(codex.with_name("claude").read_text())
    run_tick(root, env, "--fix-engine", "codex" if change == "fresh" else "claude", "pr:7")
    if change not in ("fresh", "lost-reply", "lost-label"):
        assert not (root / "launches").exists() and not (root / "pushes.jsonl").exists()
        assert label(root) == "ai:needs-human-decision" and json.loads(receipt.read_text()) == first
        return
    assert label(root) == "ai:fixing", reports(root)[-1]
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    assert marker["engine"] == ("codex" if change == "fresh" else "claude")
    if change == "fresh":
        codex.write_text(reviewer)
    assert marker["dispatch_id"] != first["dispatch"]["dispatch_id"]
    assert marker["approved_input_sha256"] != first["dispatch"]["approved_input_sha256"]
    assert (root / "launches").read_text() == "fix\n"
    assert reports(root) == [*history, request]
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:reviewing"
    wait_for_artifact(work / "completion.json")
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:ready-for-human"
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("move", ["before-post", "after-post"])
def test_failed_codex_conflict_launch_rechecks_the_head_before_each_write(branches, report, move):
    root, env, git, advance = branches
    original = review_at(report, advance(), env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text("ai:changes-requested")
    # Change the PR only after the final launch check and the unstarted
    # lease. A post can also race the change between the two remote writes.
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    boundary = 'if os.environ.get("BLOCK_PROMPT") and work.is_dir():'
    fixture = gh.read_text()
    assert fixture.count(boundary) == 1
    gh.write_text(fixture.replace(boundary, f'''
if (work / "dispatch.json").exists() and ({move!r} == "before-post" or len(reports) > 1):
    os.environ["LOOP_TEST_SHA"] = "d" * 40
    (root / "moved").touch()
''' + boundary))
    run_tick(root, dict(env, BLOCK_PROMPT="1"), "--fix-engine", "codex", "pr:7")
    assert (root / "moved").exists()
    assert len(reports(root)) == (1 if move == "before-post" else 2)
    assert label(root) == "ai:changes-requested" and not workflow_edits(root)
    assert not (root / ".claude/worktrees/pr-7/dispatch.json").exists()
    assert not (root / "launches").exists() and not (root / "pushes.jsonl").exists()


@pytest.mark.parametrize("failure,engine,reason", [
    ("skill", "claude", "prompt-bound skill"),
    ("configuration", "codex", "invalid dispatch configuration"),
    ("credentials", "claude-ds", "missing credentials"),
])
@pytest.mark.parametrize("conflict", [True, False])
def test_failure_after_staging_resumes_a_lost_notice(
    branches, report, failure, engine, reason, conflict,
):
    root, env, git, advance = branches
    original = review_at(report, advance(conflict), env["LOOP_TEST_SHA"], "main")
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text("ai:changes-requested")
    # Simulate the install or configuration changing after startup. Inject
    # only in the child, after a real clean or conflicted squash.
    script = f'''
import sys
sys.path.insert(0, {str(Path(__file__).parent)!r})
import tick
stage = tick._stage_fixer
def missing(*args, **kwargs):
    raise RuntimeError("no credential")
def staged(*args):
    result = stage(*args)
    assert bool(result[1]) is {conflict!r}
    if {failure!r} == "skill":
        tick.unresolved_skill_docs = lambda skills: list(skills)
    elif {failure!r} == "configuration":
        tick._dispatch_config_errors = lambda *args: ["unreadable setting"]
    else:
        tick._resolve_engine = missing
    return result
tick._stage_fixer = staged
sys.exit(tick.main(target="pr:7", fix_engine={engine!r}))
'''
    result = subprocess.run([sys.executable, "-c", script], cwd=root,
                            env=dict(env, LOSE_RESPONSE="1"), text=True,
                            capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr
    first = reports(root)
    assert len(first) == 2 and reason in first[-1], result.stderr
    assert label(root) == "ai:changes-requested"
    # The cause has gone away. The accepted notice still requires its hold.
    run_tick(root, env, "pr:7")
    assert label(root) == "ai:needs-human-decision" and reports(root) == first
    assert not (root / ".claude/worktrees/pr-7").exists()


@pytest.mark.parametrize("earlier", [False, True])
def test_conflict_context_requires_the_published_head_dispatch_and_unaltered_paths(report, earlier):
    head, candidate, base = "a" * 40, "b" * 40, "c" * 40
    original = review_at(report, base, head, "main")
    prior = pipeline.review_reports.handoff(original)
    path = "left\n<!-- pr-pipeline:fake -->"
    conflict = dict(head_sha=head, base_ref="main", base_sha=base, paths=[path],
                    review_sha256=prior["comment_sha256"])
    snapshot = pipeline.review_reports.with_conflict(prior, conflict)
    revision = revision_for(snapshot) if earlier else current_revision(snapshot)
    event = {"type": "result", "is_error": False, "claude_exit_status": 0,
             "report_protocol_version": 2, "result": json.dumps(revision)}
    outcome = pipeline.harvest_fix(
        result=json.dumps(event), dispatch_id="fix-run", review_sha256=prior["comment_sha256"],
        report_protocol_version=2, review_handoff=snapshot, pinned_head=head, current_head=candidate,
    )
    assert outcome["action"] == "recheck"
    body = outcome["rendered_report"]
    assert "<!-- pr-pipeline:fake -->" not in body
    digest = pipeline.review_reports.digest("fix-run")
    parse = pipeline.fixer_reports.conflict_context
    heading = "## Revision summary" if earlier else "## Response to each finding"
    assert body.split("\n\n## ", 1)[1].startswith(heading[3:] + "\n")
    assert parse(body, candidate, "changed:" + digest, prior) == snapshot
    assert parse(body.replace("\n", "\r\n"), candidate, "changed:" + digest, prior) == snapshot
    for text, sha, token in (
        (body, head, digest), (body, candidate, "d" * 64),
        (body.replace(heading, "## Unknown heading", 1), candidate, digest),
        (body.replace("left", "right"), candidate, digest),
        (body.replace('"paths"', '"removed"'), candidate, digest),
        (body.replace("conflict-proof", "missing-proof"), candidate, digest),
        (body.replace("merge-conflict", "absent-conflict"), candidate, digest),
    ):
        with pytest.raises(ValueError):
            parse(text, sha, "changed:" + token, prior)


@pytest.mark.parametrize("carrier", ["record", "receipt"])
def test_conflict_inputs_are_owed_until_a_later_review(tmp_path, carrier):
    root = str(tmp_path)
    owes = publication.owes_conflict_inputs
    assert not owes(root, 7, ["first"])
    if carrier == "record":
        publication.record_conflict(root, 7, ["first\r\nline\n"], confirmed=True)
    else:
        digest = pipeline.review_reports.digest("first\nline")
        publication.pin(root, dict(stage="fix", pr_number=7, publication={"tree": "a" * 40},
                                   review_handoff={"conflict": {"review_sha256": digest}}))
    assert owes(root, 7, ["older", "first\nline"])
    assert not owes(root, 7, ["first\nline", "later"])
    if carrier == "record":
        with pytest.raises(publication.Refused, match="missing"):
            owes(root, 7, ["older"])
        publication._conflict_path(root, 7).write_text("{")
        with pytest.raises(publication.Refused, match="Invalid"):
            owes(root, 7, ["first\nline"])
        publication.clear_conflict(root, 7)
        assert not owes(root, 7, ["first\nline"])
    else:
        # The caller authenticates the withdrawn review and refuses the launch.
        assert owes(root, 7, ["older"])


def test_saved_conflict_request_changes_only_after_its_notice(tmp_path):
    root, reviews = str(tmp_path), ["review"]
    first, second = (dict(source(name, body="Check " + name)) for name in "AB")
    path = publication._conflict_path(root, 7)

    def save(request=None, notices=(), history=reviews):
        publication.record_conflict(root, 7, history, request, notices, confirmed=True)

    publication.record_conflict_notice(root, 7, "no record yet")
    assert not path.exists()
    save()
    save(first)
    saved = path.read_bytes()
    save(first)
    for request in (None, second, dict(first, id="C"), dict(first, body="Check less")):
        with pytest.raises(publication.Refused, match="approved request"):
            save(request, ["Setup failed", ""])
    assert path.read_bytes() == saved
    publication.record_conflict_notice(root, 7, "Setup\r\nfailed\n")
    for request, notices in ((None, ["Setup\nfailed"]), (second, ["Setup\nfailed differently"]), (second, [])):
        with pytest.raises(publication.Refused, match="approved request"):
            save(request, notices)
    save(second, ["earlier", "Setup\nfailed"])
    # The same notice cannot replace the answer it already received.
    with pytest.raises(publication.Refused, match="approved request"):
        save(first, ["Setup\nfailed"])
    # Another review replaces the record only if history shows that it is later.
    saved = path.read_bytes()
    for history in (["another review"], ["earlier review", "another review"]):
        with pytest.raises(publication.Refused, match="review"):
            save(first, ["Setup\nfailed"], history)
    assert path.read_bytes() == saved
    save(history=["review", "later review"])
    assert json.loads(path.read_text())["request"] is None
    valid = json.loads(path.read_text())
    for damage in ({"request": {}}, {"request": "A"}, {"notice": None}, {"extra": ""}, {"confirmed": 1}):
        publication.write(path, {**valid, **damage})
        saved = path.read_bytes()
        publication.record_conflict_notice(root, 7, "The record is damaged")
        with pytest.raises(publication.Refused, match="Invalid"):
            publication.owes_conflict_inputs(root, 7, reviews)
        with pytest.raises(publication.Refused, match="Invalid"):
            save(history=["review", "later review"])
        assert path.read_bytes() == saved


def test_only_a_provisional_selection_can_pin_a_valid_comparison(tmp_path):
    root = str(tmp_path)
    path = publication._conflict_path(root, 7)
    publication.record_conflict(root, 7, ["review"], confirmed=False)
    selection = json.loads(path.read_text())
    pair = ["a" * 40, "b" * 40]
    publication.write(path, {**selection, "comparison": pair})
    assert publication._conflict_record(root, 7)["comparison"] == pair
    assert publication.needs_conflict_history(root, 7)
    with pytest.raises(publication.Refused, match="comparison"):
        publication.record_conflict(root, 7, ["review", "later"], confirmed=False)
    for bad in (None, {}, [], "ab", pair[:1], pair + ["c" * 40], [None, pair[1]], [pair[0], "-q"]):
        publication.write(path, {**selection, "comparison": bad})
        with pytest.raises(publication.Refused, match="Invalid"):
            publication._conflict_record(root, 7)
    publication.write(path, {**selection, "confirmed": True, "comparison": pair})
    with pytest.raises(publication.Refused, match="Invalid"):
        publication._conflict_record(root, 7)


def test_first_selection_binds_only_when_a_conflict_is_confirmed(tmp_path):
    root = str(tmp_path)
    first, second = (dict(source(name, body="Check " + name)) for name in "AB")
    path = publication._conflict_path(root, 7)

    def save(reviews, request=None, *, confirmed=False):
        publication.record_conflict(root, 7, reviews, request, confirmed=confirmed)

    for reviews, request in ((["review"], None), (["review"], second), (["earlier"], first)):
        # Each ordinary selection can change until Git confirms a conflict.
        publication.clear_conflict(root, 7)
        save(["review"], first)
        selected = path.read_bytes()
        save(reviews, request)
        assert path.read_bytes() == selected
        assert not publication.owes_conflict_inputs(root, 7, reviews)
        with pytest.raises(publication.Refused, match="missing"):
            save(reviews, request, confirmed=True)
        # A refusal still confirms the conflict against the original selection.
        assert json.loads(path.read_text()) == {**json.loads(selected), "confirmed": True}
    publication.record_conflict_notice(root, 7, "Setup failed")
    save(["review"], first, confirmed=True)
    record = json.loads(path.read_text())
    assert record["confirmed"] is True and record["notice"]
    assert publication.owes_conflict_inputs(root, 7, ["review"])
    save(["review"], first)
    assert json.loads(path.read_text()) == record
    # A proven later review starts again as an ordinary selection.
    save(["review", "later"])
    assert json.loads(path.read_text())["confirmed"] is False


def test_published_fix_answers_the_review_that_preceded_it(report):
    head, base = "a" * 40, "b" * 40
    original, later = (review_at(dict(report, reasoning=text), base, head, "main") for text in ("First", "Second"))
    fix = (f"{pipeline.FIX_MARKER}\n<!-- pr-pipeline:changed {'c' * 64} -->\n\n"
           f"- Outcome: `recheck` → `{pipeline.LABEL_REVISED}`")
    question = fix.replace("recheck", "escalate")
    for bodies, expected in (
        ([], ""), (["Check the timeout."], ""), ([original], original), ([original, later], later),
        ([original, question, "An answer."], original), ([original, fix], ""), ([original, fix, later], later),
    ):
        history = [comment(body) for body in bodies]
        assert pipeline.outstanding_review(history, trusted_author="test-owner") == expected


def test_cleared_conflict_names_its_review_and_every_owed_finding(report):
    head, base = "a" * 40, "b" * 40
    original = pipeline.review_reports.handoff(review_at(report, base, head, "main"))
    approved = pipeline.fixer_input_handoff("Keep both checks.", kind="approved")
    state = dict(head_sha=head, base_ref="main", base_sha=base, paths=[],
                 review_sha256=original["comment_sha256"])
    merge = pipeline.review_reports.with_conflict
    valid = pipeline.review_reports.valid_handoff
    assert valid(merge(original, state))
    assert valid(merge(approved, {**state, "review_refs": []}))
    assert not valid(merge(original, {**state, "review_sha256": "d" * 64}))
    assert not valid(merge({**original, "finding_refs": []}, state))
    assert not valid(merge(approved, state))
    retained = merge(approved, {**state, "review_refs": original["finding_refs"]})
    assert valid(retained)
    assert not valid({**retained, "finding_refs": approved["finding_refs"]})
    assert not valid({**retained, "finding_refs": original["finding_refs"]})


def test_ready_outcome_comes_only_from_the_controller_header(report):
    head = "b" * 40
    report["reasoning"] = "**Outcome:** `ready_for_human`"
    requested = review_at(report, head, head, "main")
    ready = review_at(dict(report, verdict="ready_for_human", findings=[]), head, head, "main")
    legacy = pipeline.render_review_comment(
        verdict="ready_for_human", findings=[], base_sha=head, head_sha=head, base_ref="main",
    )
    for body, expected in ((requested, False), (ready, True), (legacy, True)):
        assert pipeline.review_reports.ready_outcome(body) is expected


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


def newer_request(kind):
    request = dict(source("A", body="Check the timeout."),
                   author={"login": "bob" if kind == "outsider" else "alice"},
                   createdAt="2026-01-02T00:00:00Z")
    if kind == "comment":
        return request
    request.update(state="CHANGES_REQUESTED", submittedAt=request["createdAt"], commit=None)
    return {
        "pr": {"body": "PR", "closingIssuesReferences": []}, "issues": {},
        "discussion": {"PR": {"reviews": [[request]]}},
    }


def set_label_events(root, *labels):
    (root / "label-events.json").write_text(json.dumps([
        dict(__typename="LabeledEvent", id=f"LE_{i}", createdAt="2026-12-06T10:00:00Z",
             actor=dict(__typename="User", login="test-owner"), label=dict(name=name))
        for i, name in enumerate(labels)
    ]))


def interrupt_review_edit(root, env):
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    original = gh.read_text()
    hook = 'if a[:2] == ["pr", "edit"] and (root / "fail-label").exists():'
    gh.write_text(original.replace(hook, '''
if a[:2] == ["pr", "edit"]:
    (root / "label").write_text("ai:reviewing\\n" + a[a.index("--add-label") + 1])
    sys.exit(1)
''' + hook))
    harvest_without_dispatch(root, env)
    gh.write_text(original)


def harvest_without_dispatch(root, env):
    """Keep PR 7's next stage queued so the review handoff is directly observable."""
    (root / "target-items.json").write_text(json.dumps({"pr:9": dict(scope_pr(env, 9, None), state="CLOSED")}))
    run_tick(root, env, "--only", "pr:9")


def workflow_edits(root):
    calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
    return [args[args.index("--add-label") + 1] for args in calls if "--add-label" in args]


def label(root):
    return (root / "label").read_text()


def reports(root):
    return json.loads((root / "reports.json").read_text())


def current_revision(snapshot):
    """Emit the exact shape the controller requests from today's writers."""
    draft = revision_for(snapshot, test_evidence="The regression checks preserve both changes.")
    fields = pipeline.fixer_reports.schema()["required"]
    return {key: draft[key] for key in fields}


def run_tick(root, env, *args, check=True):
    script = Path(__file__).parents[1] / "tick.sh"
    result = subprocess.run(["bash", str(script), *args], cwd=root, env=env, text=True,
                            capture_output=True, timeout=60)
    if check:
        assert result.returncode == 0, result.stderr
        assert not (root / "unexpected").exists(), (root / "unexpected").read_text()
    return result


def launched_refs(root):
    """Wait for the single fixer and return the finding IDs it must answer."""
    assert label(root) == "ai:fixing", tick_log_text(root)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    assert (root / "launches").read_text() == "fix\n"
    marker = json.loads((work / "dispatch.json").read_text())
    return {ref.split(":", 1)[1] for ref in marker["review_handoff"]["finding_refs"]}


def held_without_side_effects(root, env):
    """A lost input must hold on this tick and on the next two."""
    for _ in range(3):
        assert label(root) == "ai:needs-human-decision", tick_log_text(root)
        assert not (root / "launches").exists() and not (root / "pushes.jsonl").exists()
        run_tick(root, env, "pr:7")


def tick_with(root, env, patch, *, only=""):
    """Run a real targeted tick in a child after applying one fault."""
    scope = f"only={only!r}" if only else "target='pr:7'"
    script = (f"import os, signal, subprocess, sys\nsys.path.insert(0, {str(Path(__file__).parent)!r})\n"
              f"import tick\n{patch}\nsys.exit(tick.main({scope}, fix_engine='claude'))\n")
    return subprocess.run([sys.executable, "-B", "-c", script], cwd=root, env=env, text=True,
                          capture_output=True, timeout=60)


def cleanup(root, env, git):
    """Remove the scratch that a stopped setup left behind."""
    if (root / ".claude/worktrees/pr-7").exists():
        git("worktree", "remove", "--force", str(root / ".claude/worktrees/pr-7"))


def clear_target_after_squash(root, env, git):
    """Revert the conflict on the real target after a conflicted squash, before any receipt."""
    git("revert", "--no-edit", "HEAD")
    env["LOOP_TEST_BASE"] = git("rev-parse", "HEAD")
    result = tick_with(root, env, '''
stage = tick._stage_fixer
def staged(*args):
    result = stage(*args)
    assert result[1]["paths"] == ["worker"]
    subprocess.run([os.environ["LOOP_TEST_GIT"], "push", os.environ["LOOP_TEST_REMOTE"], "main"], check=True)
    return result
tick._stage_fixer = staged''')
    assert result.returncode == 0, result.stderr


RESOLVER = r'''
import json, os, subprocess, sys
from pathlib import Path
import signal
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.171.0")
    sys.exit(0)
root = Path(os.environ["LOOP_TEST_ROOT"])
with (root / "launches").open("a") as log:
    log.write("fix\n")
prompt = sys.stdin.read()
marker = json.loads(Path("dispatch.json").read_text())
git = os.environ["LOOP_TEST_GIT"]
index = Path(subprocess.check_output([git, "rev-parse", "--git-path", "index"], text=True).strip())
unmerged = index.read_bytes()
if "tree" in marker["publication"]:
    tree = subprocess.check_output([git, "write-tree"], text=True).strip()
    assert tree == marker["publication"]["tree"] and tree in prompt
    assert not subprocess.check_output([git, "ls-files", "-u"])
else:
    entries = subprocess.check_output([git, "ls-files", "--stage", "-z"])
    digest = subprocess.check_output([git, "hash-object", "--stdin"], input=entries).decode().strip()
    assert digest == marker["publication"]["index"] and digest in prompt
if os.environ.get("RESOLUTION") == "file-directory":
    displaced, = marker["review_handoff"]["conflict"]["paths"]
    assert displaced.encode() in subprocess.check_output([git, "ls-files", "-u", "-z"])
    Path(displaced).rename("saved-file")
    subprocess.run([git, "add", "--", displaced, "saved-file"], check=True)
elif "index" in marker["publication"]:
    assert subprocess.check_output([git, "ls-files", "-u"]).count(b"worker") == 3
    assert Path("unrelated").read_text() == "keep\n"
    assert "wait(launcher_pid)" in Path("worker").read_text()
    assert "assert process_group_dead()" in Path("worker").read_text()
report.update(dispatch_id=marker["dispatch_id"], pinned_head=marker["head_sha"],
              review_sha256=marker["review_sha256"])
report["findings"] = [dict(report["findings"][0], reference=ref, change="worker retains wait and assertion")
                      for ref in marker["review_handoff"]["finding_refs"]]
case = os.environ.get("RESOLUTION")
if case in ("ambiguous", "no-change"):
    report["published_head"] = marker["head_sha"]
    report["outcome"] = "NEEDS_HUMAN_DECISION" if case == "ambiguous" else "NO_CHANGES_RECHECK_NEEDED"
    for finding in report["findings"]:
        finding["disposition"] = "unresolved" if case == "ambiguous" else "no-change"
else:
    if case not in ("markers", "file-directory"):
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
if marker["engine"] == "codex":
    assert "--approve-for-me" in sys.argv
    print(json.dumps({"type": "item.completed",
                      "item": {"type": "agent_message", "text": json.dumps(report)}}))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 5}}))
else:
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "result": json.dumps(report), "structured_output": report}))
'''
