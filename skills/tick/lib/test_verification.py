"""Durable empty-grant evidence across launch, completion and publication."""

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest
from test_dispatch import existing_dispatch_sources  # noqa: F401

import pipeline
import tick
from conftest import (
    REVISED_PR_BODY, STALE_PR_BODY, fixer_body_provenance, fixer_gh_json,
    fixer_git, fixer_harvest_gh, fixer_harvest_marker, fixer_harvest_scratch,
    fixer_revision_file, fixer_harvest_completion, implementer_harvest_decision, fixer_result,
)


@pytest.fixture
def implementer_handoff(tmp_path, monkeypatch, published_implementation):
    """Real reconciliation/harvest files, with only external peers replaced."""
    root = tmp_path / "worktrees"
    wt = root / "issue-7"
    wt.mkdir(parents=True)
    implementer_harvest_decision(wt, dispatch_id="implement-7", verification_unconfigured=True)
    (wt / "completion.json").write_text(fixer_harvest_completion("implement-7"))
    (wt / "result.json").write_text(json.dumps({
        "result": f"Implementation head: {'e' * 40}\nVERIFICATION_UNCONFIGURED_WAIVER\nIMPLEMENTATION_COMPLETE",
        "claude_exit_status": 0, "is_error": False,
    }))
    state = {"labels": [], "headRefOid": "e" * 40, "body": "Human PR body"}
    calls = []
    fault = {"kind": "", "reads": 0}

    def gh_json(*args):
        if args[:2] == ("pr", "list"):
            return [{"number": 12, "isCrossRepository": False}]
        if args[:2] == ("issue", "view"):
            if args[-1] == "state,labels":
                if fault["kind"] == "issue-read":
                    raise subprocess.CalledProcessError(1, "gh")
                if fault["kind"] == "issue-hold":
                    return {"state": "OPEN", "labels": [{"name": "ai:needs-human-decision"}]}
                if fault["kind"] == "issue-malformed":
                    return {"state": "OPEN"}
            return {"state": "OPEN", "labels": [{"name": "ai:implementing"}]}
        assert args[:2] == ("pr", "view"), args
        fields = args[args.index("--json") + 1]
        if "body" in fields:
            fault["reads"] += 1
            if fault["kind"] == "read" or (fault["kind"] == "late-read" and fault["reads"] == 2):
                raise subprocess.CalledProcessError(1, "gh")
            if fault["kind"] == "malformed":
                return {"labels": [], "headRefOid": 7, "body": None}
            if fault["reads"] == 2:
                if fault["kind"] == "body":
                    state["body"] = "Concurrent human edit"
                elif fault["kind"] == "head":
                    state["headRefOid"] = "f" * 40
                elif fault["kind"] == "hold":
                    state["labels"] = [{"name": "ai:needs-human-decision"}]
                elif fault["kind"] == "progressed":
                    state["labels"] = [{"name": "ai:changes-requested"}]
        return dict(state)

    def gh(*args):
        assert args[:2] == ("pr", "edit"), args
        calls.append("body")
        if fault["kind"] == "edit":
            raise subprocess.CalledProcessError(1, "gh")
        state["body"] = Path(args[args.index("--body-file") + 1]).read_text()

    def converge(*args, **kwargs):
        calls.append("issue labels")
        return fault["kind"] != "converge"

    def relabel(*args):
        calls.append("pr label")
        state["labels"] = [{"name": args[-1]}]

    monkeypatch.setattr(tick.process_control, "pid_is_alive", lambda _: False)
    monkeypatch.setattr(tick, "gh_json", gh_json)
    monkeypatch.setattr(tick, "gh_text", lambda *args: "7" if args[1] == "list" else "OPEN")
    monkeypatch.setattr(tick, "gh", gh)
    monkeypatch.setattr(tick, "relabel", relabel)
    monkeypatch.setattr(tick, "_converge_pipeline_labels", converge)
    monkeypatch.setattr(tick, "cleanup_scratch", lambda *args: calls.append("cleanup"))
    return root, wt, state, calls, fault


@pytest.mark.parametrize("stage", ["implement", "fix"])
@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("edit_after_lease", [False, True])
@pytest.mark.usefixtures("managed_fixer_target")
@pytest.mark.usefixtures("ready_issue")
def test_dispatch_pins_grants_warning_and_completion_requirement(tmp_path, monkeypatch, stage, configured, edit_after_lease):
    cfg = tmp_path / "operator.toml"
    cfg.write_text('[defaults]\nverify_tools = ' + ('["custom-check *"]' if configured else '[]'))
    monkeypatch.setenv("PR_PIPELINE_CONFIG", str(cfg))
    monkeypatch.setattr(tick, "WT_ROOT", str(tmp_path / "worktrees"))
    log = tick.TickLog.open(str(tmp_path / "log"))

    original_write = pipeline.atomic_write

    def write(path, data):
        original_write(path, data)
        if edit_after_lease and Path(path).name == "dispatch.json":
            cfg.write_text('[defaults]\nverify_tools = ' + ('[]' if configured else '["changed-check *"]'))

    monkeypatch.setattr(pipeline, "atomic_write", write)
    with (
        mock.patch.object(tick, "git", side_effect=fixer_git(tmp_path)),
        mock.patch.object(tick, "gh_json", side_effect=lambda *args: (
            {"defaultBranchRef": {"name": "main"}}
            if args[:2] == ("repo", "view") else fixer_gh_json()(*args)
        )),
        mock.patch.object(tick, "gh_text", side_effect=lambda *args: {
            "baseRefName": "main", "headRefOid": "a" * 40, "headRefName": "feature",
        }[args[args.index("--json") + 1]]),
        mock.patch.object(tick.subprocess, "Popen", return_value=mock.Mock(pid=12345)) as launch,
        mock.patch.object(tick, "relabel"),
    ):
        if stage == "implement":
            tick._dispatch_one_implementer(issue_number=7, issue_title="Work", tick_log=log)
        else:
            tick._dispatch_one_fixer(pr_number=7, tick_log=log)
    launch.assert_called_once()
    wt = tmp_path / "worktrees" / ("issue-7" if stage == "implement" else "pr-7")
    marker = json.loads((wt / "dispatch.json").read_text())
    assert marker["verification_unconfigured"] is not configured
    assert pipeline.valid_marker(marker)
    prompt = (wt / "prompt.txt").read_text()
    # The report schema names the optional waiver for both configurations;
    # only the dispatch-owned configuration section can require its use.
    verification_context = prompt.split("Verification configuration for this dispatch:\n", 1)[1] if stage == "fix" else prompt
    assert ("VERIFICATION_UNCONFIGURED_WAIVER" in verification_context) is not configured
    argv = launch.call_args.args[0]
    grants = argv[argv.index("--allowedTools") + 1]
    assert ("Bash(custom-check *)" in grants) is configured
    warnings = [e for e in log.tail() if e["action"] == "verification_unconfigured"]
    assert len(warnings) == (0 if configured else 1)
    if warnings:
        assert warnings[0]["dispatch_id"] == marker["dispatch_id"]


@pytest.mark.parametrize("stage", ["implement", "fix"])
@pytest.mark.usefixtures("managed_fixer_target")
@pytest.mark.usefixtures("ready_issue")
def test_codex_prompt_names_the_commands_this_dispatch_resolved(tmp_path, monkeypatch, stage):
    """Codex gets no grants, so the prompt is its only copy of the operator's commands."""
    cfg = tmp_path / "operator.toml"
    commands = ["sh ./check.sh --mode={fast}", "custom-check *", "legacy-check:*"]
    cfg.write_text(f"[defaults]\nverify_tools = {json.dumps(commands)}\n")
    monkeypatch.setenv("PR_PIPELINE_CONFIG", str(cfg))
    monkeypatch.setattr(tick, "WT_ROOT", str(tmp_path / "worktrees"))
    log = tick.TickLog.open(str(tmp_path / "log"))
    original_write = pipeline.atomic_write

    def write(path, data):
        original_write(path, data)
        if Path(path).name == "dispatch.json":
            cfg.write_text('[defaults]\nverify_tools = ["changed-check"]\n')

    monkeypatch.setattr(pipeline, "atomic_write", write)
    with (
        mock.patch.object(tick, "git", side_effect=fixer_git(tmp_path)),
        mock.patch.object(tick, "gh_json", side_effect=lambda *args: (
            {"defaultBranchRef": {"name": "main"}}
            if args[:2] == ("repo", "view") else fixer_gh_json()(*args)
        )),
        mock.patch.object(tick, "gh_text", side_effect=lambda *args: {
            "baseRefName": "main", "headRefOid": "a" * 40, "headRefName": "feature",
        }[args[args.index("--json") + 1]]),
        mock.patch.object(tick.subprocess, "Popen", return_value=mock.Mock(pid=12345)) as launch,
        mock.patch.object(tick, "relabel"),
    ):
        if stage == "implement":
            tick._dispatch_one_implementer(issue_number=7, issue_title="Work", impl_engine="codex", tick_log=log)
        else:
            tick._dispatch_one_fixer(pr_number=7, impl_engine="codex", tick_log=log)
    launch.assert_called_once()
    wt = tmp_path / "worktrees" / ("issue-7" if stage == "implement" else "pr-7")
    prompt = (wt / "prompt.txt").read_text()
    context = prompt.split("Verification configuration for this dispatch:\n", 1)[1]
    for command in commands:
        assert f"\n- {command}\n" in context
    assert "` *` or `:*` is not part of the command" in context
    assert "changed-check" not in prompt
    assert "Bash(" not in context


@pytest.mark.parametrize("stage", ["implement", "fix"])
@pytest.mark.parametrize("waiver", [False, True])
def test_empty_grant_success_requires_explicit_waiver(stage, waiver):
    if stage == "implement":
        line = "VERIFICATION_UNCONFIGURED_WAIVER\n" if waiver else ""
        event = {"result": f"Implementation head: {'a' * 40}\n{line}IMPLEMENTATION_COMPLETE",
                 "is_error": False, "claude_exit_status": 0}
        decision = pipeline.harvest_implementation(result=json.dumps(event), verification_unconfigured=True)
    else:
        marker = json.loads(fixer_harvest_marker())
        decision = pipeline.harvest_fix(
            result=fixer_result(waiver=waiver), verification_unconfigured=True,
            dispatch_id=marker["dispatch_id"], pinned_head=marker["head_sha"], current_head=marker["head_sha"],
            review_sha256=marker["review_sha256"], review_handoff=marker["review_handoff"],
            report_protocol_version=marker["report_protocol_version"],
        )
    success = "create_pr" if stage == "implement" else "recheck"
    assert decision["action"] == (success if waiver else "escalate")
    assert ("candidate" in decision) == waiver


@pytest.mark.parametrize("failure", [{}, {"is_error": True}, {"claude_exit_status": 1}])
def test_controlled_candidate_requires_successful_writer_exit(failure):
    head = "b" * 40
    result = {"result": f"Implementation head: {head}\nIMPLEMENTATION_COMPLETE",
              "is_error": False, "claude_exit_status": 0, **failure}
    decision = pipeline.harvest_implementation(
        result=json.dumps(result), engine="claude")
    if failure:
        assert decision["action"] == "escalate" and "candidate" not in decision
    else:
        assert decision["action"] == "create_pr" and decision["candidate"] == head


@pytest.mark.parametrize("engine", ["claude", "claude-ds"])
def test_claude_transport_rejects_an_explicitly_different_engine(engine):
    assert pipeline.valid_write_transport({"result": "legacy"}, engine)
    assert pipeline.valid_write_transport({"engine": engine}, engine)
    payload = {"engine": "codex", "is_error": False, "engine_exit_status": 0,
               "turn_completed": True, "result": "NEEDS_HUMAN_DECISION"}
    assert not pipeline.valid_write_transport(payload, engine)
    marker = {"engine": engine, "dispatch_id": "implement-7-publish-run"}
    assert pipeline.held_completion_outcome(
        "implement", payload, fix_marker=marker,
    ) == pipeline.OUTCOME_UNRECOGNIZED


@pytest.mark.parametrize("engine", ["claude", "claude-ds", "codex"])
def test_implementation_cli_pins_writer_adapter(tmp_path, engine):
    result = tmp_path / "result.json"
    result.write_text(json.dumps({
        "result": f"Implementation head: {'a' * 40}\nIMPLEMENTATION_COMPLETE",
        "engine": "codex", "is_error": False, "engine_exit_status": 0,
        "turn_completed": True, "claude_exit_status": 1,
    }))
    proc = subprocess.run([sys.executable, pipeline.__file__, "harvest-implementation",
                           "--result", str(result),
                           "--engine", engine], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["action"] == ("create_pr" if engine == "codex" else "escalate")


@pytest.mark.parametrize("state", ["OPEN", "CLOSED"])
def test_held_implementation_keeps_reconciled_contract(tmp_path, state):
    work = tmp_path / "issue-7"
    work.mkdir()
    implementer_harvest_decision(work, dispatch_id="impl-7-publish-run", publication={
        "repo": "example/project", "remote": "origin", "branch": "agent/issue-7",
        "tree": "a" * 40,
    })
    (work / "result.json").write_text(json.dumps({"result": "IMPLEMENTATION_COMPLETE"}))

    def classify(*args, **kwargs):
        implementer_harvest_decision(work)  # Swap in a legacy marker after validation.
        return "complete", "dead", False

    labels = {"labels": [{"name": "ai:implementing"}, {"name": "ai:needs-human-decision"}]}
    with mock.patch.object(tick, "gh_text", return_value=state), \
         mock.patch.object(tick, "gh_json", return_value=labels), \
         mock.patch.object(tick, "_classify_marker", side_effect=classify):
        decision = tick._reconcile_one(7, str(work), tick._IMPLEMENTER_CONFIG, None)
    assert decision["held_result_outcome"] == pipeline.OUTCOME_UNRECOGNIZED


def test_controlled_implementation_rejects_duplicate_result_keys(tmp_path):
    a, b = "a" * 40, "b" * 40
    raw = (f'{{"result":"Implementation head: {a}\\nIMPLEMENTATION_COMPLETE",'
           f'"result":"Implementation head: {b}\\nIMPLEMENTATION_COMPLETE",'
           '"is_error":false,"claude_exit_status":0}')
    marker = {"engine": "claude", "dispatch_id": "impl-7"}
    decision = pipeline.harvest_implementation(result=raw)
    assert decision["action"] == "escalate" and "candidate" not in decision
    (tmp_path / "dispatch.json").write_text(json.dumps(marker))
    (tmp_path / "result.json").write_text(raw)
    assert tick._held_result_outcome(str(tmp_path), tick._IMPLEMENTER_CONFIG) == pipeline.OUTCOME_UNRECOGNIZED


@pytest.mark.parametrize("engine_body", [False, True])
def test_implementer_harvest_composes_warning_from_marker(tmp_path, published_implementation, engine_body):
    wt = tmp_path / "issue-7"
    wt.mkdir()
    decision = implementer_harvest_decision(wt, dispatch_id="implement-7", verification_unconfigured=True)
    (wt / "result.json").write_text(json.dumps({
        "result": f"Implementation head: {'e' * 40}\nVERIFICATION_UNCONFIGURED_WAIVER\nIMPLEMENTATION_COMPLETE",
        "claude_exit_status": 0, "is_error": False,
    }))
    if engine_body:
        (wt / ".pr-body.md").write_text("A useful change\n\n" + REVISED_PR_BODY)
    bodies = []

    def gh_text(*args):
        if args[:2] == ("pr", "create"):
            bodies.append(Path(args[args.index("--body-file") + 1]).read_text() if "--body-file" in args else args[args.index("--body") + 1])
        return "https://github.com/test/repo/pull/12"

    def gh_json(*args):
        if args[:2] == ("issue", "view"):
            return {"state": "OPEN", "labels": [{"name": "ai:implementing"}]}
        if args[1] == "list":
            return []
        return {"labels": [], "headRefOid": "e" * 40, "body": bodies[0]}

    with (
        mock.patch.object(tick, "gh_json", side_effect=gh_json),
        mock.patch.object(tick, "gh_text", side_effect=gh_text),
        mock.patch.object(tick, "relabel"),
        mock.patch.object(tick, "_converge_pipeline_labels", return_value=True),
        mock.patch.object(tick, "cleanup_scratch"),
        mock.patch.object(tick, "git"),
    ):
        tick._harvest_one_implementer(decision, str(tmp_path))
    assert len(bodies) == 1
    assert "Verification unconfigured:" in bodies[0]
    if not engine_body:
        assert "passed before" not in bodies[0]
        assert "- [x]" not in bodies[0]


@pytest.mark.parametrize("current_empty,historical,replacement", [
    (True, False, True), (True, False, False), (False, True, True),
])
@pytest.mark.parametrize("retry", [False, True])
def test_fixer_harvest_preserves_warning(tmp_path, current_empty, historical, replacement, retry):
    warning = pipeline.VERIFICATION_WARNING
    live = STALE_PR_BODY + ("\n" + warning + "\n" if historical else "")
    wt_root, wt = fixer_harvest_scratch(tmp_path)
    (wt / "dispatch.json").write_text(fixer_harvest_marker(
        pr_body=fixer_body_provenance(live), verification_unconfigured=current_empty,
    ))
    (wt / "result.json").write_text(fixer_result(waiver=True))
    if replacement:
        (wt / ".pr-body-revision.md").write_text(fixer_revision_file(REVISED_PR_BODY))
    if retry:
        live = pipeline.with_verification_warning(
            REVISED_PR_BODY if replacement else live, required=True,
        )
    calls, staged = [], []
    with fixer_harvest_gh(calls, staged, live_body=live), mock.patch.object(tick, "cleanup_scratch"):
        tick.harvest_fixers(wt_root=str(wt_root))
    assert calls == ["pr edit", "pr comment", "converge"]
    assert staged[0][1].count(warning) == 1


@pytest.mark.parametrize("value", [None, "true", 1, [], {}])
def test_marker_rejects_malformed_verification_state(value):
    assert not pipeline.valid_marker(json.loads(fixer_harvest_marker(verification_unconfigured=value)))


@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("failure", ["edit", "hold", "body", "head", "read"])
def test_warning_publication_failure_retains_custody(tmp_path, replacement, failure):
    wt_root, wt = fixer_harvest_scratch(tmp_path)
    (wt / "dispatch.json").write_text(fixer_harvest_marker(
        pr_body=fixer_body_provenance(STALE_PR_BODY), verification_unconfigured=True,
    ))
    (wt / "result.json").write_text(fixer_result(waiver=True))
    if replacement:
        (wt / ".pr-body-revision.md").write_text(fixer_revision_file(REVISED_PR_BODY))
    failure_args = {
        "edit": {"edit_fails": True},
        "hold": {"mutation_labels": ("ai:fixing", "ai:needs-human-decision")},
        "body": {"mutation_body": "Human edit"},
        "head": {"mutation_head": "f" * 40},
        "read": {"mutation_read_fails": True},
    }[failure]
    calls, staged = [], []
    with fixer_harvest_gh(calls, staged, live_body=STALE_PR_BODY, **failure_args), mock.patch.object(tick, "cleanup_scratch") as cleanup:
        tick.harvest_fixers(wt_root=str(wt_root))
    assert calls == (["pr edit"] if failure == "edit" else [])
    cleanup.assert_not_called()
    assert (wt / "dispatch.json").exists()


@pytest.mark.parametrize("report", [
    "VERIFICATION_UNCONFIGURED_WAIVER\nNEEDS_HUMAN_DECISION",
    "Denied required check. NEEDS_HUMAN_DECISION",
    "Mention VERIFICATION_UNCONFIGURED_WAIVER inline\nIMPLEMENTATION_COMPLETE",
])
def test_waiver_never_turns_blocked_or_missing_evidence_into_success(report):
    assert pipeline.harvest_implementation(
        result=json.dumps({"result": report}), verification_unconfigured=True,
    )["action"] == "escalate"


@pytest.mark.parametrize("live", ["", "Human-authored PR without an issue closure."])
def test_warning_append_does_not_require_engine_body_revision_provenance(tmp_path, live):
    wt_root, wt = fixer_harvest_scratch(tmp_path)
    (wt / "dispatch.json").write_text(fixer_harvest_marker(verification_unconfigured=True))
    (wt / "result.json").write_text(fixer_result(waiver=True))
    calls, staged = [], []
    with fixer_harvest_gh(calls, staged, live_body=live), mock.patch.object(tick, "cleanup_scratch"):
        tick.harvest_fixers(wt_root=str(wt_root))
    assert calls == ["pr edit", "pr comment", "converge"]
    assert staged[0][1].strip() == pipeline.with_verification_warning(live, required=True).strip()


@pytest.mark.parametrize("fault", ["absent", "unreadable", "invalid", "legacy", "changed"])
def test_implementation_resume_requires_reconciled_marker(implementer_handoff, fault):
    root, wt, state, calls, _ = implementer_handoff
    path = wt / "dispatch.json"
    marker = json.loads(path.read_text())
    marker.update(dispatch_id="impl-7-publish-run", publication={
        "repo": "example/project", "remote": "origin", "branch": "agent/issue-7",
        "tree": "a" * 40,
    })
    path.write_text(json.dumps(marker))
    result = json.dumps({
        "result": f"Implementation head: {'b' * 40}\n{pipeline.VERIFICATION_WAIVER}\nIMPLEMENTATION_COMPLETE",
        "is_error": False, "claude_exit_status": 0,
    })
    (wt / "result.json").write_text(result)
    attempts = tick.Attempts(str(root), "issue-")
    attempts.incr(7)
    decision = tick._reconcile_one(7, str(wt), tick._IMPLEMENTER_CONFIG, None, attempts=attempts)
    assert decision["action"] == "harvest"
    assert state["headRefOid"] == "e" * 40  # existing PR at a competing head
    if fault == "absent":
        path.unlink()
    elif fault == "unreadable":
        path.rename(wt / "original")
        path.mkdir()  # opening this path raises even when the test runs as root
    elif fault == "invalid":
        del marker["publication"]
        path.write_text(json.dumps(marker))
    elif fault == "legacy":
        del marker["publication"]
        path.write_text(json.dumps({**marker, "dispatch_id": "impl-7-old"}))
    else:
        path.write_text(json.dumps({**marker, "base_ref": "other"}))

    with mock.patch.object(tick, "writer_publication") as publisher:
        tick._harvest_one_implementer(decision, str(root), attempts=attempts)
    assert calls == []
    publisher.assert_not_called()
    assert attempts.read(7) == 1
    assert (wt / "result.json").read_text() == result


def test_fixer_harvest_rejects_marker_replaced_after_reconciliation(tmp_path):
    root, wt = fixer_harvest_scratch(tmp_path)
    path = wt / "dispatch.json"
    path.write_text(fixer_harvest_marker())
    calls = []
    with fixer_harvest_gh(calls, [], live_body="Owner edit"):
        decision = tick._reconcile_one(12, str(wt), tick._FIXER_CONFIG, None)
        assert decision["action"] == "harvest"
        path.write_text(fixer_harvest_marker(dispatch_id="fix-12-replacement"))
        tick._harvest_one_fixer(decision, str(root))
    assert calls == [] and (wt / "result.json").exists()


@pytest.mark.parametrize("progressed", [False, True])
def test_existing_pr_warning_precedes_handoff_and_preserves_progress(implementer_handoff, progressed):
    root, wt, state, calls, fault = implementer_handoff
    if progressed:
        state["labels"] = [{"name": "ai:changes-requested"}]
    tick.harvest_implementers(wt_root=str(root))
    assert calls == ["body", *([] if progressed else ["pr label"]), "issue labels", "cleanup"]
    assert state["body"].startswith(pipeline.VERIFICATION_WARNING + "\n\n")
    if progressed:
        assert state["labels"] == [{"name": "ai:changes-requested"}]


@pytest.mark.parametrize("failure", [
    "read", "late-read", "malformed", "edit", "hold", "body", "head",
    "issue-read", "issue-hold", "issue-malformed",
])
def test_existing_pr_warning_failure_retains_custody(implementer_handoff, failure):
    root, wt, state, calls, fault = implementer_handoff
    fault["kind"] = failure
    tick.harvest_implementers(wt_root=str(root))
    assert calls == (["body"] if failure == "edit" else [])
    assert (wt / "dispatch.json").exists()
    assert (wt / "result.json").exists()
    assert (wt / "completion.json").exists()


@pytest.mark.parametrize("changed_between_retries", [False, True])
def test_existing_pr_retry_rechecks_warning_after_landed_write(implementer_handoff, changed_between_retries):
    root, wt, state, calls, fault = implementer_handoff
    fault["kind"] = "converge"
    tick.harvest_implementers(wt_root=str(root))
    assert calls == ["body", "pr label", "issue labels"]
    assert (wt / "dispatch.json").exists()
    if changed_between_retries:
        state["body"] = "Later human revision"
    calls.clear()
    fault.update(kind="", reads=0)
    tick.harvest_implementers(wt_root=str(root))
    assert calls == (["body"] if changed_between_retries else []) + ["issue labels", "cleanup"]
    assert state["body"].startswith(pipeline.VERIFICATION_WARNING + "\n\n")
    assert state["body"].count(pipeline.VERIFICATION_WARNING) == 1


def test_existing_pr_progress_during_warning_check_is_preserved(implementer_handoff):
    root, wt, state, calls, fault = implementer_handoff
    fault["kind"] = "progressed"
    tick.harvest_implementers(wt_root=str(root))
    assert calls == []
    assert state["labels"] == [{"name": "ai:changes-requested"}]
    fault.update(kind="", reads=0)
    tick.harvest_implementers(wt_root=str(root))
    assert calls == ["body", "issue labels", "cleanup"]
    assert state["labels"] == [{"name": "ai:changes-requested"}]


@pytest.mark.parametrize("tail", [
    "\n<!--\n{warning}\n-->", "\n<!--", "\n```\n{warning}",
    "\n<details>\n{warning}", "\n<textarea>\n{warning}",
])
@pytest.mark.parametrize("stage", ["implement", "fix"])
def test_controller_warning_is_visible_before_engine_markdown(tmp_path, tail, stage):
    body = REVISED_PR_BODY + tail.format(warning=pipeline.VERIFICATION_WARNING)
    if stage == "implement":
        (tmp_path / ".pr-body.md").write_text("Title\n" + body)
        args = tick._implementation_pr_create_args(str(tmp_path), 7, verification_unconfigured=True)
        published = Path(args[args.index("--body-file") + 1]).read_text()
    else:
        root, wt = fixer_harvest_scratch(tmp_path)
        live = STALE_PR_BODY + "\n\n" + pipeline.VERIFICATION_WARNING
        (wt / "dispatch.json").write_text(fixer_harvest_marker(
            pr_body=fixer_body_provenance(live), verification_unconfigured=False,
        ))
        (wt / ".pr-body-revision.md").write_text(fixer_revision_file(body))
        calls, staged = [], []
        with fixer_harvest_gh(calls, staged, live_body=live), mock.patch.object(tick, "cleanup_scratch"):
            tick.harvest_fixers(wt_root=str(root))
        assert calls == ["pr edit", "pr comment", "converge"]
        published = staged[0][1]
    # A complete first paragraph cannot be captured by any following Markdown.
    assert published.startswith(pipeline.VERIFICATION_WARNING + "\n\n")
    assert body.strip() in published


@pytest.mark.parametrize("sentinel,fn", [
    ("IMPLEMENTATION_COMPLETE", pipeline.harvest_implementation),
    ("FIXES_PUSHED_RECHECK_NEEDED", pipeline.harvest_fix),
])
@pytest.mark.parametrize("final", ["{sentinel}", "inline {sentinel}", "{sentinel} trailing"])
def test_waiver_belongs_to_the_authoritative_sentinel(sentinel, fn, final):
    report = f"VERIFICATION_UNCONFIGURED_WAIVER\n{sentinel}\nExample ends.\n" + final.format(sentinel=sentinel)
    assert fn(result=json.dumps({"result": report}), verification_unconfigured=True)["action"] == "escalate"


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("waiver", [False, True])
def test_no_change_completion_composes_with_empty_grant_waiver(empty, waiver):
    report = "Finding: guard\nDecision: no-change\nReason: Already present.\n"
    if waiver:
        report += pipeline.VERIFICATION_WAIVER + "\n"
    report += "NO_CHANGES_RECHECK_NEEDED"
    result = pipeline.harvest_fix(
        result=json.dumps({"result": report}), verification_unconfigured=empty,
        pinned_head="a" * 40, current_head="a" * 40,
        dispatch_id="fix-12", review_sha256="b" * 64,
    )
    assert result["action"] == ("recheck" if waiver == empty else "escalate")


@pytest.mark.parametrize("existing_warning", [False, True])
def test_existing_pr_hold_keeps_implementation_custody(implementer_handoff, existing_warning):
    root, wt, state, calls, fault = implementer_handoff
    state["labels"] = [{"name": "ai:needs-human-decision"}]
    if existing_warning:
        state["body"] = pipeline.with_verification_warning(state["body"], required=True)
    tick.harvest_implementers(wt_root=str(root))
    assert calls == []
    assert (wt / "dispatch.json").exists()
    assert tick.Attempts(str(root), tick._IMPLEMENTER_CONFIG.attempts_key_prefix).read(7) == 0


def test_no_change_fixer_harvest_requires_and_publishes_empty_grant_evidence(tmp_path):
    root, wt = fixer_harvest_scratch(tmp_path)
    (wt / "dispatch.json").write_text(fixer_harvest_marker(
        verification_unconfigured=True,
    ))
    (wt / "result.json").write_text(fixer_result(candidate="d" * 40, waiver=True))
    calls, staged = [], []
    with fixer_harvest_gh(calls, staged, live_body=STALE_PR_BODY, live_head="d" * 40), mock.patch.object(tick, "cleanup_scratch") as cleanup:
        tick.harvest_fixers(wt_root=str(root))
    assert calls == ["pr edit", "pr comment", "converge"]
    assert staged[0][1].startswith(pipeline.VERIFICATION_WARNING + "\n\n")
    assert "pr-pipeline:no-change" in staged[1][1]
    cleanup.assert_called_once()


@pytest.mark.parametrize("empty", [False, True])
def test_historical_hidden_warning_is_restored_without_a_replacement(tmp_path, empty):
    root, wt = fixer_harvest_scratch(tmp_path)
    live = STALE_PR_BODY + "\n<!--\n" + pipeline.VERIFICATION_WARNING + "\n-->"
    (wt / "dispatch.json").write_text(fixer_harvest_marker(verification_unconfigured=empty))
    (wt / "result.json").write_text(fixer_result(waiver=True))
    calls, staged = [], []
    with fixer_harvest_gh(calls, staged, live_body=live), mock.patch.object(tick, "cleanup_scratch"):
        tick.harvest_fixers(wt_root=str(root))
    assert calls == ["pr edit", "pr comment", "converge"]
    assert staged[0][1].startswith(pipeline.VERIFICATION_WARNING + "\n\n")
    assert live.strip() in staged[0][1]
