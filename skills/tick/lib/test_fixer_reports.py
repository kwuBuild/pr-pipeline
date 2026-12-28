"""Versioned fixer evidence through the real launch, harvest and re-review path."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pipeline
import pytest

from conftest import REVISED_PR_BODY, STALE_PR_BODY, fixer_revision_file, replace_writer_marker, publication_remote

from test_smoke_loop import loop_repo, tick_log_text, write_peer  # noqa: F401
from test_review_reports import (  # noqa: F401
    comment, harvest, install_reviewer_shim, path_report, report, report_repo, run_report_tick,
    wait_for_artifact, wait_for_engine_result,
)


@pytest.fixture
def original(report):
    report["findings"] *= 3
    report["findings"] = [dict(f, id=f"F{i}") for i, f in enumerate(report["findings"], 1)]
    return review_at(report, "b" * 40, "a" * 40)


@pytest.fixture
def revision(original):
    return revision_for(pipeline.review_reports.handoff(original))


@pytest.fixture
def concise_report(revision):
    for field in ("revision_summary", "documentation", "remaining_work", "additional_context"):
        del revision[field]
    revision.update(verification="No exceptions.",
                    test_evidence="- `test_retry` — retains the source. Before the fix the retry lost it.")
    for finding in revision["findings"]:
        finding["evidence"] = "The source survives a failed post."
    return revision


@pytest.fixture
def path_review(path_report):
    return harvest(path_report, version=4)["comment_body"]


@pytest.fixture
def path_revision(path_review):
    return path_response(path_review)


def test_pinned_paths_cannot_use_unversioned_sentinel(path_review):
    snapshot = pipeline.review_reports.handoff(path_review)
    marker = dict(dispatch_id="fix", review_handoff=snapshot, review_sha256=snapshot["comment_sha256"])
    payload = dict(result=pipeline.SENTINEL_FIXES_PUSHED, is_error=False, claude_exit_status=0)
    held = pipeline.held_completion_outcome("fix", payload, fix_marker=marker)
    decision = pipeline.harvest_fix(
        result=json.dumps(payload), pinned_head="a" * 40, current_head="b" * 40, **marker)
    assert (held, decision["action"]) == (pipeline.OUTCOME_UNRECOGNIZED, "escalate")


@pytest.mark.parametrize("case", [
    "complete", "wrong-review", "wrong-finding", "blank", "bad-kind", "missing-array", "duplicate-added",
    "unresolved", "added-unresolved", "human", "downgrade", "no-change",
])
def test_path_proof_binds_ordinary_and_held_harvest(path_review, path_revision, case):
    report = path_revision
    first, second = report["findings"]
    answer = first["path_answers"][0]
    if case == "wrong-review":
        answer["reference"] = "e" * 64 + ":F1:P1"
    if case == "wrong-finding":
        answer["reference"] = second["path_answers"][0]["reference"]
    if case == "blank":
        answer["evidence"] = " "
    if case == "bad-kind":
        answer["kind"] = "ok"
    if case == "missing-array":
        del first["path_answers"]
    if case == "duplicate-added":
        first["added_paths"] *= 2
    if case == "added-unresolved":
        first["added_paths"][0]["kind"] = "unresolved"
    if case in ("unresolved", "human"):
        answer.update(kind="unresolved", evidence="Fault injection unavailable.")
    if case == "human":
        first["disposition"] = "unresolved"
        report.update(outcome=pipeline.fixer_reports.HUMAN, published_head=report["pinned_head"])
    if case == "downgrade":
        report["report_protocol_version"] = 2
        for finding in report["findings"]:
            del finding["path_answers"], finding["added_paths"]
    if case == "no-change":
        report.update(outcome=pipeline.fixer_reports.NO_CHANGE, published_head=report["pinned_head"])
        for finding in report["findings"]:
            finding["disposition"] = "no-change"
    version = report["report_protocol_version"]
    event = dict(is_error=False, claude_exit_status=0, report_protocol_version=version, result=json.dumps(report))
    marker = dict(dispatch_id="fix-run", head_sha=report["pinned_head"], review_sha256=report["review_sha256"],
                  review_handoff=pipeline.review_reports.handoff(path_review))
    held = pipeline.held_completion_outcome("fix", event, report_protocol_version=version, fix_marker=marker)
    result = pipeline.harvest_fix(
        result=json.dumps(event), dispatch_id=marker["dispatch_id"], pinned_head=marker["head_sha"],
        current_head=marker["head_sha"], report_protocol_version=version,
        review_handoff=marker["review_handoff"], review_sha256=marker["review_sha256"])
    if case in ("complete", "no-change"):
        assert held == report["outcome"] and result["action"] == "recheck"
    elif case == "human":
        assert held == report["outcome"] and result["action"] == "escalate"
        assert not result["validation_reason"] and answer["evidence"] in result["comment_body"]
    else:
        assert held == pipeline.OUTCOME_UNRECOGNIZED
        assert result["action"] == "escalate" and result["validation_reason"]


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize("case", ["complete", "missing", "duplicate", "substituted", "comment"])
def test_tick_enforces_path_answers_before_publication(report_repo, path_report, engine, case):
    root, env = report_repo
    if case == "comment":
        original = "Please correct the retry behavior."
        snapshot = pipeline.review_reports.comment_handoff(original)
        template = revision_for(snapshot)
    else:
        original = harvest(path_report, version=4)["comment_body"]
        snapshot = pipeline.review_reports.handoff(original)
        template = path_response(original)
        answers = template["findings"][0]["path_answers"]
        if case == "missing":
            answers.pop()
        if case == "duplicate":
            answers.append(answers[0])
        if case == "substituted":
            answers[-1]["reference"] = template["findings"][0]["reference"] + ":P4"
    prepare_fixer(root, env, original, engine=engine, template=template)
    if engine == "codex":
        install_codex_fixer(env)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    assert marker["review_handoff"] == snapshot
    assert marker["report_protocol_version"] == template["report_protocol_version"]
    assert json.dumps(snapshot) in (work / "prompt.txt").read_text()
    if case != "comment":
        assert not pipeline.valid_marker(dict(marker, report_protocol_version=2), expected_stage="fix")
        assert "path_answers" in (work / "prompt.txt").read_text()
        if engine == "claude":
            args = json.loads((root / "fixer-argv.json").read_text())
            schema = json.loads(args[args.index("--json-schema") + 1])
            assert {"added_paths", "path_answers"} <= set(schema["properties"]["findings"]["items"]["required"])
    source = (work / "result.json").read_bytes()
    install_reviewer_shim(root, env, dict(path_report, verdict="ready_for_human", findings=[]))
    if case == "missing":
        # Interrupt the escalation before its first successful post.
        (root / "fail-comment").touch()
        run_report_tick(root, env)
        assert not (root / "published-head").exists()
        assert (work / "result.json").read_bytes() == source
        (root / "fail-comment").unlink()
    run_report_tick(root, env)
    published = json.loads((root / "reports.json").read_text())
    assert len(published) == 2 and published[0] == original
    [manifest] = work.parent.glob(".harvest-evidence/pr-7-*/fix-manifest.json")
    assert manifest.with_name("result.json").read_bytes() == source
    assert json.loads(manifest.read_text())["review_handoff"] == snapshot
    if case not in ("complete", "comment"):
        assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
        assert not (root / "published-head").exists() and not (root / "reviewer-argv.json").exists()
        assert json.loads(manifest.read_text())["validation_reason"]
        assert (root / "fixer-launches").read_text() == "1"
        return
    assert (root / "published-head").exists()
    wait_for_artifact(work / "completion.json")
    prompt = next(arg for arg in json.loads((root / "reviewer-argv.json").read_text()) if "Review PR #7" in arg)
    assert original in prompt and published[1] in prompt and json.dumps(snapshot) in prompt
    if case == "complete":
        assert "Added" in published[1] and "offline retry" in published[1]
        for finding in template["findings"]:
            for answer in finding["path_answers"] + finding["added_paths"]:
                assert answer["evidence"] in published[1]
    else:
        assert snapshot["version"] == 3 and snapshot["finding_refs"][0].endswith(":C1")
    run_report_tick(root, env)
    assert (root / "label").read_text() == pipeline.LABEL_READY_FOR_HUMAN


def test_revisited_head_posts_fresh_findings_and_reaches_cap_once(report):
    history = []
    base = "c" * 40
    heads = ["a" * 40, "b" * 40, "a" * 40]
    for index, head in enumerate(heads):
        fix_round, _ = pipeline.latest_fixer_context(history, trusted_author="test-owner")
        report["findings"][0]["explanation"] = f"Finding from review {index + 1}"
        args = dict(review_obj=report, comments=history, trusted_author="test-owner",
                    pinned_base=base, current_base=base, pinned_head=head, current_head=head,
                    pinned_base_ref="main", current_base_ref="main", fix_round=fix_round,
                    report_protocol_version=2, threshold=3)
        decision = pipeline.decide_review_harvest(**args)
        assert decision["post_comment"] and decision["rounds_after"] == index + 1
        review = decision["comment_body"]
        assert report["findings"][0]["explanation"] in review
        history.append(comment(review))
        replay = pipeline.decide_review_harvest(**args)
        assert not replay["post_comment"] and replay["rounds_after"] == index + 1
        if index == 2:
            assert decision["label"] == replay["label"] == pipeline.LABEL_MAX_ITERATIONS
            break
        assert decision["label"] == pipeline.LABEL_CHANGES_REQUESTED
        dispatch = f"fix-7-publish-{index}"
        next_head = heads[index + 1]
        revision = revision_for(pipeline.review_reports.handoff(review), dispatch_id=dispatch,
                                pinned_head=head, published_head=next_head)
        fix = harvest_revision(review, revision, dispatch_id=dispatch, pinned_head=head,
                               current_head=head)
        assert fix["action"] == "recheck"
        # A lost receipt can duplicate the same fixer comment.
        history.extend([comment(fix["rendered_report"])] * 2)


def test_full_mixed_report_preserves_markdown_and_all_finding_references(original, revision):
    result = harvest_revision(original, revision)
    assert result["candidate"] == revision["published_head"]
    assert not result["label"] and not result["post_comment"]
    for field in ("revision_summary", "verification", "documentation", "remaining_work", "additional_context"):
        assert revision[field] in result["rendered_report"]
    for finding in revision["findings"]:
        for field in ("reference", "assessment", "evidence", "change"):
            assert finding[field] in result["rendered_report"]


@pytest.mark.parametrize("exit_status,completed,valid", [(0, True, True), (1, True, False), (0, False, False), (True, True, False)])
def test_codex_transport_preserves_versioned_revision_validation(revision, exit_status, completed, valid):
    payload = {"engine": "codex", "engine_exit_status": exit_status, "turn_completed": completed,
               "is_error": False, "report_protocol_version": 2, "result": json.dumps(revision)}
    parsed, problem = pipeline.fixer_reports.parse_result(payload, 2, engine="codex")
    assert (parsed == revision) == valid
    assert bool(problem) != valid


@pytest.mark.parametrize("engine_failed", [True, False])
def test_only_a_failed_engine_quota_result_names_a_provider_cooldown(original, engine_failed):
    """Prose that mentions a limit, in a run the engine completed, starts nothing."""
    payload = {"type": "result", "is_error": engine_failed, "claude_exit_status": int(engine_failed),
               "report_protocol_version": 2, "result": "quota exceeded"}
    if engine_failed:
        payload["api_error_status"] = 429
    result = pipeline.harvest_fix(
        result=json.dumps(payload), pinned_head="a" * 40, current_head="a" * 40,
        dispatch_id="fix-run", review_sha256=pipeline.review_reports.digest(original),
        report_protocol_version=2, review_handoff=pipeline.review_reports.handoff(original),
    )
    assert result["action"] == "escalate" and result["label"] == pipeline.LABEL_NEEDS_HUMAN
    assert result.get("failure_class") == ("quota_or_limit" if engine_failed else None)
    assert ("`quota_or_limit`" in result["comment_body"]) is engine_failed


@pytest.mark.parametrize("defect", ["missing", "duplicate", "unknown", "bare", "version", "dispatch", "head", "review", "waiver", "error", "duplicate-key"])
def test_invalid_new_report_holds_without_retry_or_legacy_fallback(original, revision, defect):
    extra = {}
    raw = None
    if defect == "missing":
        revision["findings"].pop()
        # A rejected proposal must describe the live branch.
        revision["dispatch_id"] = "fix-7-publish-123"
        extra.update(dispatch_id=revision["dispatch_id"], current_head=revision["pinned_head"])
    elif defect == "duplicate":
        revision["findings"].append(copy.deepcopy(revision["findings"][0]))
    elif defect == "unknown":
        revision["findings"][0]["reference"] += "unknown"
    elif defect == "bare":
        raw = pipeline.SENTINEL_FIXES_PUSHED
    elif defect == "version":
        revision["report_protocol_version"] = True
    elif defect == "dispatch":
        revision["dispatch_id"] = "another-run"
    elif defect == "head":
        revision["published_head"] = revision["pinned_head"]
    elif defect == "review":
        revision["review_sha256"] = "0" * 64
    elif defect == "waiver":
        extra["verification_unconfigured"] = True
    elif defect == "error":
        extra["engine_exit"] = 1
    else:
        raw = json.dumps(revision).replace('"outcome":', '"outcome": "NEEDS_HUMAN_DECISION", "outcome":')
    result = harvest_revision(original, revision, raw=raw, **extra)
    assert result["label"] == pipeline.LABEL_NEEDS_HUMAN
    assert result["action"] == "escalate"
    assert result["validation_reason"]
    if defect == "missing":
        assert revision["published_head"] not in result["comment_body"]


def test_schema_is_built_from_the_report_field_sets(concise_report):
    schema = pipeline.fixer_reports.schema(2)
    assert set(schema["properties"]) == set(concise_report)
    assert set(schema["required"]) == pipeline.fixer_reports.REQUIRED
    assert pipeline.fixer_reports.validation_problem(concise_report, 2) == ""
    assert schema["additionalProperties"] is False
    finding = schema["properties"]["findings"]["items"]
    assert set(finding["properties"]) == set(finding["required"]) == pipeline.fixer_reports.FINDING_FIELDS
    assert schema["properties"]["report_protocol_version"]["const"] == 2


@pytest.mark.parametrize("change", [
    {"verification": " "}, {"test_evidence": None}, {"documentation": "Partial earlier report."},
])
def test_concise_report_rejects_missing_text_and_mixed_fields(original, concise_report, change):
    result = harvest_revision(original, dict(concise_report, **change))
    assert result["validation_reason"]
    assert result["action"] == "escalate"


@pytest.mark.parametrize("state", ["ready", "warning-only"])
def test_refused_publication_keeps_valid_report_at_live_head(original, concise_report, state):
    concise_report["dispatch_id"] = "fix-7-publish-123"
    live = concise_report["pinned_head"]
    result = harvest_revision(
        original, concise_report, dispatch_id=concise_report["dispatch_id"], current_head=live,
        body_revision=state, publication_error="Git rejected publication.",
    )
    assert result["action"] == "escalate" and result["label"] == pipeline.LABEL_NEEDS_HUMAN
    body = result["comment_body"]
    assert f"head `{live}` → `{live}`" in body and "Git rejected publication." in body
    assert body == result["rendered_report"] and not result["validation_reason"]
    assert body.count(concise_report["test_evidence"]) == 1
    assert all(f["reference"] in body for f in concise_report["findings"])
    assert "Fixes pushed" not in body and "pr-pipeline:changed" not in body
    assert "PR body: replaced" not in body and "PR body: preserved" not in body
    assert "#new-and-changed-tests" not in body


@pytest.mark.parametrize("body_revision", ["", "warning-only"])
@pytest.mark.parametrize("observations", ["", "Replaying a failed post retained the source."])
def test_unchanged_body_keeps_no_test_reason_and_waiver(original, concise_report, body_revision, observations):
    concise_report.update(outcome=pipeline.fixer_reports.NO_CHANGE, published_head=concise_report["pinned_head"],
                          test_evidence=observations, verification="No tests changed. Existing coverage exercises retries.",
                          verification_waiver=pipeline.VERIFICATION_WAIVER)
    for finding in concise_report["findings"]:
        finding["disposition"] = "no-change"
    result = harvest_revision(original, concise_report, body_revision=body_revision, verification_unconfigured=True,
                              current_head=concise_report["pinned_head"])
    assert result["action"] == "recheck"
    body = result["rendered_report"]
    assert "PR body: replaced" not in body and "Fixes pushed" not in body
    assert concise_report["verification"] in body and "**Status:** passed" in body
    assert pipeline.VERIFICATION_WAIVER in body
    if observations:
        assert body.count(observations) == 1
    assert body.count("](#new-and-changed-tests)") == len(concise_report["findings"])


@pytest.mark.parametrize("state", ["ready", "conflict"])
def test_no_test_reason_follows_the_body_write(original, concise_report, state):
    reason = "No tests changed. The revision only corrects the commit message."
    concise_report.update(test_evidence="", verification=reason)
    body = harvest_revision(original, concise_report, body_revision=state)["rendered_report"]
    assert (reason in body) is (state == "conflict")
    assert ("#new-and-changed-tests" in body) is (state == "ready")


@pytest.mark.parametrize("state,escalated", [
    ("closure-drift", False), ("truncated", False), ("ready", True), ("warning-only", True),
    ("stale-head", True), ("stale-head", False),
])
def test_withheld_evidence_survives_without_publication_claims(original, concise_report, state, escalated):
    if escalated:
        concise_report.update(outcome=pipeline.fixer_reports.HUMAN, verification_status="unavailable",
                              published_head=concise_report["pinned_head"],
                              verification="Required probe unavailable. The service refused the request.")
        concise_report["findings"][0]["disposition"] = "unresolved"
    result = harvest_revision(original, concise_report, body_revision=state,
                              current_head=concise_report["published_head"])
    assert result["action"] == ("escalate" if escalated else "recheck")
    body = result["rendered_report"]
    assert body.count(concise_report["test_evidence"]) == 1
    assert "PR body: replaced" not in body and "PR body: preserved" not in body
    assert "#new-and-changed-tests" not in body
    if state == "stale-head":
        assert "expected revision head" in body and "head it pushed" not in body
    if escalated:
        assert "Fixes pushed" not in body
        assert concise_report["verification"] in body and "**Status:** unavailable" in body
    else:
        assert "PR body: left unchanged" in body


def test_structured_report_is_harvested_despite_prose_in_final_message(original, revision):
    raw = "The PR body replacement is written, which is the last step before the report.\n" + json.dumps(revision)
    result = harvest_revision(original, revision, raw=raw, structured=revision,
                              report_transport=pipeline.fixer_reports.STRUCTURED_TRANSPORT)
    assert result["candidate"] == revision["published_head"]
    assert result["action"] == "recheck"
    assert revision["revision_summary"] in result["rendered_report"]


@pytest.mark.parametrize("structured", [None, "text", ["list"]])
def test_structured_dispatch_without_structured_object_names_missing_report(original, revision, structured):
    result = harvest_revision(original, revision, structured=structured, omit_structured=structured is None,
                              report_transport=pipeline.fixer_reports.STRUCTURED_TRANSPORT)
    assert result["label"] == pipeline.LABEL_NEEDS_HUMAN
    assert result["validation_reason"] == pipeline.fixer_reports.MISSING_STRUCTURED_REPORT
    assert "structured" in result["validation_reason"]


def test_structured_report_keeps_specific_semantic_and_binding_reasons(original, revision):
    revision["findings"].pop()
    result = harvest_revision(original, revision, structured=revision,
                              report_transport=pipeline.fixer_reports.STRUCTURED_TRANSPORT)
    assert result["validation_reason"] == "Missing or unknown originating finding references."
    revision["outcome"] = "DONE"
    result = harvest_revision(original, revision, structured=revision,
                              report_transport=pipeline.fixer_reports.STRUCTURED_TRANSPORT)
    assert result["validation_reason"] == "Unknown revision outcome."


def test_structured_report_rejects_unknown_finding_reference(original, revision):
    revision["dispatch_id"] = "fix-7-publish-run"
    revision["findings"][0]["reference"] += "unknown"
    result = harvest_revision(
        original, revision, structured=revision, dispatch_id=revision["dispatch_id"],
        current_head=revision["pinned_head"], report_transport=pipeline.fixer_reports.STRUCTURED_TRANSPORT,
    )
    assert result["label"] == pipeline.LABEL_NEEDS_HUMAN
    assert result["action"] == "escalate"
    assert result["validation_reason"] == "Missing or unknown originating finding references."


def test_unresolved_structured_report_can_explain_unavailable_verification(original, revision):
    revision.update(dispatch_id="fix-7-publish-run", outcome=pipeline.SENTINEL_NEEDS_HUMAN_DECISION,
                    verification_status="unavailable", published_head=revision["pinned_head"])
    revision["findings"][0]["disposition"] = "unresolved"
    result = harvest_revision(
        original, revision, structured=revision, dispatch_id=revision["dispatch_id"],
        current_head=revision["pinned_head"], report_transport=pipeline.fixer_reports.STRUCTURED_TRANSPORT,
    )
    assert result["label"] == pipeline.LABEL_NEEDS_HUMAN
    assert not result["validation_reason"]
    assert "**Status:** unavailable" in result["comment_body"]
    assert revision["additional_context"] in result["comment_body"]


def test_inflight_text_dispatch_ignores_structured_output(original, revision):
    # A dispatch launched before the schema transport keeps its text parse,
    # whatever the result carries: the marker, not the content, decides.
    raw = "Prose first.\n" + json.dumps(revision)
    result = harvest_revision(original, revision, raw=raw, structured=revision)
    assert result["label"] == pipeline.LABEL_NEEDS_HUMAN
    assert "Missing or malformed JSON revision report" in result["validation_reason"]
    assert harvest_revision(original, revision)["candidate"] == revision["published_head"]


def test_held_fixer_outcome_reads_structured_report_for_structured_marker(original, revision):
    marker = dict(dispatch_id="fix-run", head_sha="a" * 40,
                  review_sha256=pipeline.review_reports.digest(original),
                  review_handoff=pipeline.review_reports.handoff(original),
                  report_transport=pipeline.fixer_reports.STRUCTURED_TRANSPORT)
    result = {"report_protocol_version": 2, "is_error": False, "claude_exit_status": 0,
              "result": "Prose first.\n" + json.dumps(revision), "structured_output": revision}
    assert pipeline.held_completion_outcome("fix", result, report_protocol_version=2,
                                             fix_marker=marker) == pipeline.SENTINEL_FIXES_PUSHED
    del result["structured_output"]
    assert pipeline.held_completion_outcome("fix", result, report_protocol_version=2,
                                             fix_marker=marker) == pipeline.OUTCOME_UNRECOGNIZED


@pytest.mark.parametrize("change", ["none", "value", "stage", "unversioned"])
def test_marker_accepts_report_transport_only_for_versioned_fixer(original, change):
    marker = dict(engine="claude", stage="fix", pr_number=7, deadline=9999999999,
                  publication={"repo": "a/b", "remote": "origin", "branch": "fix", "tree": "a" * 40},
                  base_ref="main", base_sha="b" * 40, head_sha="a" * 40,
                  pre_label=pipeline.LABEL_CHANGES_REQUESTED, dispatch_id="fix-run", state="launching",
                  report_protocol_version=2, review_sha256=pipeline.review_reports.digest(original),
                  review_handoff=pipeline.review_reports.handoff(original),
                  report_transport=pipeline.fixer_reports.STRUCTURED_TRANSPORT)
    if change == "value":
        marker["report_transport"] = "text"
    elif change == "stage":
        marker.update(stage="implement")
        for key in ("report_protocol_version", "review_sha256", "review_handoff"):
            del marker[key]
    elif change == "unversioned":
        for key in ("report_protocol_version", "review_handoff"):
            del marker[key]
    assert pipeline.valid_marker(marker) is (change == "none")


@pytest.mark.parametrize("partial_push", [False, True])
def test_unresolved_report_is_valid_reporting_and_publishes_complete_explanation(original, revision, partial_push):
    revision["outcome"] = pipeline.SENTINEL_NEEDS_HUMAN_DECISION
    revision["findings"][0]["disposition"] = "unresolved"
    if not partial_push:
        revision["published_head"] = revision["pinned_head"]
    result = harvest_revision(original, revision, current_head=revision["published_head"])
    assert result["label"] == pipeline.LABEL_NEEDS_HUMAN
    assert not result["validation_reason"]
    assert revision["additional_context"] in result["comment_body"]


def test_no_change_round_stays_bound_and_token_quotes_cannot_select_outcome(original, revision):
    revision["outcome"] = pipeline.SENTINEL_NO_CHANGES
    revision["published_head"] = revision["pinned_head"]
    for finding in revision["findings"]:
        finding["disposition"] = "no-change"
    revision["additional_context"] = "```text\nNEEDS_HUMAN_DECISION\nFIXES_PUSHED_RECHECK_NEEDED\n```"
    first = harvest_revision(original, revision, current_head="a" * 40)
    assert first["candidate"] == revision["pinned_head"] and not first["post_comment"]
    assert revision["additional_context"] in first["rendered_report"]
    assert first == harvest_revision(original, revision, current_head="a" * 40)
    token, body = pipeline.latest_fixer_context([comment(first["rendered_report"])], trusted_author="test-owner")
    assert token and body == first["rendered_report"]
    assert pipeline.fixer_original_review([comment(original), comment(body)], body, trusted_author="test-owner") == original


@pytest.mark.parametrize("value", ["x" * 60001, "界" * 21000], ids=["characters", "utf8"])
def test_oversize_preserves_rendered_evidence_and_publishes_small_notice(original, revision, value):
    revision["additional_context"] = value
    result = harvest_revision(original, revision)
    assert result["label"] == pipeline.LABEL_NEEDS_HUMAN
    assert "60,000" in result["validation_reason"]
    assert "candidate" not in result and result["replay_candidate"] == revision["published_head"]
    assert value in result["rendered_report"]
    assert pipeline.review_reports.within_limit(result["comment_body"])


@pytest.mark.parametrize("transport", [None, pipeline.fixer_reports.STRUCTURED_TRANSPORT])
@pytest.mark.parametrize("case", ["pushed", "wrong-review", "failed", "unresolved", "no-change"])
def test_oversize_retains_only_a_bound_push_for_replay(original, concise_report, transport, case):
    report = concise_report
    # Escaping reserved markers pushes only the fallback rendering over the limit.
    report["test_evidence"] = "<!--pr-pipeline:" * 3100
    if case == "wrong-review":
        report["review_sha256"] = "0" * 64
    elif case == "failed":
        report["verification_status"] = "failed"
    elif case == "unresolved":
        report["outcome"] = pipeline.SENTINEL_NEEDS_HUMAN_DECISION
    elif case == "no-change":
        report.update(outcome=pipeline.SENTINEL_NO_CHANGES, published_head=report["pinned_head"])
        for finding in report["findings"]:
            finding["disposition"] = "no-change"
    args = dict(current_head=report["published_head"], report_transport=transport, structured=report)
    if case in {"pushed", "no-change"}:
        ready = harvest_revision(original, report, body_revision="ready", **args)
        assert ready["action"] == "recheck" and ready["candidate"] == report["published_head"]
    result = harvest_revision(original, report, body_revision="conflict", **args)
    assert result["action"] == "escalate" and "candidate" not in result
    assert "60,000" in result["validation_reason"]
    assert result.get("replay_candidate") == (report["published_head"] if case == "pushed" else None)


def test_controller_markers_are_neutralized_but_fences_survive(original, revision):
    revision["additional_context"] = "```md\n<!-- pr-pipeline:review -->\n```"
    result = harvest_revision(original, revision)
    assert "```md\n&lt;!-- pr-pipeline:review -->\n```" in result["rendered_report"]


def test_held_fixer_outcome_requires_dispatch_binding_not_prose_tokens(original, revision):
    marker = dict(dispatch_id="fix-run", head_sha="a" * 40,
                  review_sha256=pipeline.review_reports.digest(original),
                  review_handoff=pipeline.review_reports.handoff(original))
    revision["additional_context"] = "The earlier run said NEEDS_HUMAN_DECISION."
    result = {"report_protocol_version": 2, "is_error": False,
              "claude_exit_status": 0, "result": json.dumps(revision)}
    assert pipeline.held_completion_outcome("fix", result, report_protocol_version=2,
                                             fix_marker=marker) == pipeline.SENTINEL_FIXES_PUSHED
    marker["dispatch_id"] = "other-run"
    assert pipeline.held_completion_outcome("fix", result, report_protocol_version=2,
                                             fix_marker=marker) == pipeline.OUTCOME_UNRECOGNIZED
    assert pipeline.held_completion_outcome("fix", result) == pipeline.OUTCOME_UNRECOGNIZED


@pytest.mark.parametrize("defect", ["version", "snapshot", "digest"])
def test_malformed_new_marker_cannot_select_legacy_completion(original, defect):
    marker = dict(engine="claude", stage="fix", pr_number=7, deadline=9999999999,
                  publication={"repo": "a/b", "remote": "origin", "branch": "fix", "tree": "a" * 40},
                  base_ref="main", base_sha="b" * 40, head_sha="a" * 40,
                  pre_label=pipeline.LABEL_CHANGES_REQUESTED, dispatch_id="fix-run", state="launching",
                  report_protocol_version=2, review_sha256=pipeline.review_reports.digest(original),
                  review_handoff=pipeline.review_reports.handoff(original))
    assert pipeline.valid_marker(marker)
    if defect == "version":
        marker["report_protocol_version"] = None
    elif defect == "snapshot":
        del marker["review_handoff"]
    else:
        marker["review_sha256"] = "0" * 64
    assert not pipeline.valid_marker(marker)


def test_resultless_new_fixer_with_unproved_tree_death_cannot_requeue_code(tmp_path, monkeypatch, original):
    import tick

    marker = dict(engine="claude", stage="fix", pr_number=7, deadline=9999999999,
                  publication={"repo": "a/b", "remote": "origin", "branch": "fix", "tree": "a" * 40},
                  base_ref="main", base_sha="b" * 40, head_sha="a" * 40,
                  pre_label=pipeline.LABEL_CHANGES_REQUESTED, dispatch_id="fix-run",
                  pid=123, pgid=123, start_time=1.0, report_protocol_version=2,
                  review_sha256=pipeline.review_reports.digest(original),
                  review_handoff=pipeline.review_reports.handoff(original))
    (tmp_path / "dispatch.json").write_text(json.dumps(marker))
    monkeypatch.setattr(tick, "gh_text", lambda *a: "OPEN")
    monkeypatch.setattr(tick, "gh_json", lambda *a: {"labels": [{"name": pipeline.LABEL_FIXING}]})
    monkeypatch.setattr(tick, "_resume_terminal_escalation", lambda *a: False)
    monkeypatch.setattr(tick, "_classify_marker", lambda *a, **kw: ("stale", "mismatched", False))
    decision = tick._reconcile_one(7, str(tmp_path), tick._FIXER_CONFIG, None)
    assert decision["action"] == "leave"
    assert (tmp_path / "dispatch.json").exists()


@pytest.mark.parametrize("case", [
    "no-change", "unresolved", "bare", "missing", "duplicate", "oversize",
    "head-mismatch", "body-head-mismatch", "empty", "absent", "invalid-utf8", "quota", "prose", "structured-missing",
    "padded-type", "replaced-marker", "integer-limit",
])
def test_real_fixer_outcomes_retain_complete_evidence_without_code_reruns(report_repo, original, report, case):
    root, env = report_repo
    prepare_fixer(root, env, original, case=case)
    if case == "body-head-mismatch":
        (root / "live-body").write_text(STALE_PR_BODY)
    install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
    run_report_tick(root, env)
    worktree = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(worktree)
    if case == "body-head-mismatch":
        # The file describes the local commit, but the report names a different one.
        result = json.loads((worktree / "result.json").read_text())
        proposal = result["structured_output"]
        (worktree / ".pr-body-revision.md").write_text(fixer_revision_file(
            REVISED_PR_BODY, dispatch_id=proposal["dispatch_id"], head=proposal["published_head"]))
        proposal["published_head"] = "c" * 40
        (worktree / "result.json").write_text(json.dumps(result))
    elif case == "replaced-marker":
        replace_writer_marker(worktree)
        marker = json.loads((worktree / "dispatch.json").read_text())
        del marker["report_protocol_version"], marker["report_transport"]
        (worktree / "dispatch.json").write_text(json.dumps(marker))
        result = json.loads((worktree / "result.json").read_text())
        result.pop("report_protocol_version", None)
        result["result"] = pipeline.SENTINEL_FIXES_PUSHED
        (worktree / "result.json").write_text(json.dumps(result))
    elif case == "prose":
        # The real stream wrapper kept the result event's structured_output,
        # and the final message holds prose that the text parse rejects.
        result = json.loads((worktree / "result.json").read_text())
        assert result["result"].startswith("The PR body replacement is written")
        assert result["structured_output"]["outcome"] == pipeline.SENTINEL_FIXES_PUSHED
    elif case == "empty":
        (worktree / "result.json").write_bytes(b"")
    elif case == "absent":
        (worktree / "result.json").unlink()
    elif case == "invalid-utf8":
        (worktree / "result.json").write_bytes(b'{"result":"\xff"}')
    elif case == "integer-limit":
        (worktree / "result.json").write_text('{"count":' + "9" * 5000 + "}")
    source = (worktree / "result.json").read_bytes() if case != "absent" else None
    run_report_tick(root, env)
    published = json.loads((root / "reports.json").read_text())
    if case == "replaced-marker":
        assert (root / "label").read_text() == pipeline.LABEL_FIXING
        assert not (root / "published-head").exists()
        assert published == [original] and (worktree / "result.json").read_bytes() == source
        assert not (root / "reviewer-argv.json").exists()
        return
    assert len(published) == 2
    if case in {"no-change", "prose"}:
        assert "re-review requested" in published[-1]
        assert "complete evidence " * 300 in published[-1]
        assert "```sh\npytest -k retry\n```" in published[-1]
        assert ("<!-- pr-pipeline:no-change " in published[-1]) is (case == "no-change")
        wait_for_artifact(worktree / "completion.json")
        run_report_tick(root, env)
        if case == "no-change":
            assert not (root / "published-head").exists()
            assert json.loads(owner_path(root).read_text())["head"] == env["LOOP_TEST_SHA"]
            history = json.loads((root / "reports.json").read_text())
            assert pipeline.count_review_rounds([comment(text) for text in history], trusted_author="test-owner") == 2
    else:
        assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
        assert not worktree.exists()
        [manifest_path] = (root / ".claude/worktrees/.harvest-evidence").glob("pr-7-*/fix-manifest.json")
        manifest = json.loads(manifest_path.read_text())
        archived = manifest_path.with_name("result.json")
        if case == "absent":
            assert not archived.exists() and manifest["source_present"] is False
        else:
            assert archived.read_bytes() == source
        if case == "structured-missing":
            assert manifest["validation_reason"] == pipeline.fixer_reports.MISSING_STRUCTURED_REPORT
            assert pipeline.fixer_reports.MISSING_STRUCTURED_REPORT in published[-1]
        if case == "oversize":
            assert not (root / "pushes.jsonl").exists()
            assert manifest["published_head"] == env["LOOP_TEST_SHA"]
            assert json.loads(owner_path(root).read_text())["head"] == env["LOOP_TEST_SHA"]
        if case in {"head-mismatch", "body-head-mismatch"}:
            assert "operator recovery" in published[-1] and "## Response to each finding" not in published[-1]
            assert "## Response to each finding" in manifest_path.with_name("fix-rendered.md").read_text()
            assert not (root / "published-head").exists()
            if case == "body-head-mismatch":
                assert (root / "live-body").read_text() == STALE_PR_BODY
                assert "different heads" in manifest["validation_reason"]
            else:
                assert "new local HEAD" in manifest["validation_reason"]
        if case == "padded-type":
            assert json.loads(source)["is_error"]
            assert not (root / "published-head").exists()
        if case == "unresolved":
            assert not manifest["validation_reason"]
            assert "complete evidence " * 300 in published[-1]
        else:
            assert manifest["validation_reason"]
        run_report_tick(root, env)
        assert json.loads((root / "reports.json").read_text()) == published
    # Only a provider limit starts the writer cooldown; the PR still escalates.
    cooldown = root / ".claude/worktrees/.engine-cooldowns/claude.json"
    assert cooldown.exists() is (case == "quota")
    if case == "quota":
        assert json.loads(cooldown.read_text())["reason"] == "quota_or_limit"
        assert "quota_or_limit" in published[-1]
    assert (root / "fixer-launches").read_text() == "1"


@pytest.mark.parametrize("fault,case", [
    (fault, case) for fault in ("comment", "label", "archive", "manifest")
    for case in ("mixed", "unresolved")
] + [("body", "mixed"), ("retarget", "mixed")])
def test_real_publication_failures_retry_without_losing_source_or_repeating_code(report_repo, original, report, fault, case):
    root, env = report_repo
    prepare_fixer(root, env, original, case=case)
    needs_warning = fault in {"body", "retarget"}
    if needs_warning:
        config = Path(env["PR_PIPELINE_CONFIG"])
        config.write_text(config.read_text().replace('["python -m pytest:*"]', '[]'))
    install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
    run_report_tick(root, env)
    worktree = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(worktree)
    source = (worktree / "result.json").read_bytes()
    (root / ".claude/worktrees/7-attempts").write_text("1")
    if fault == "archive":
        obstacle = root / ".claude/worktrees/.harvest-evidence"
        obstacle.write_text("not a directory")
    elif fault == "manifest":
        obstacle = worktree / "fix-manifest.json"
        obstacle.mkdir()
    else:
        obstacle = root / f"fail-{fault}"
        obstacle.touch()
    if needs_warning:
        # A real controller-prefixed warning is an authorized body-only update.
        assert json.loads((worktree / "dispatch.json").read_text())["verification_unconfigured"]
        result = json.loads(source)
        result["structured_output"]["verification_waiver"] = pipeline.VERIFICATION_WAIVER
        (worktree / "result.json").write_text(json.dumps(result))
        source = (worktree / "result.json").read_bytes()
    run_report_tick(root, env)
    if needs_warning:
        assert not (root / "live-body").exists()
    assert (worktree / "dispatch.json").exists()
    assert (worktree / "result.json").read_bytes() == source
    assert (root / "label").read_text() == pipeline.LABEL_FIXING
    assert int((root / ".claude/worktrees/7-attempts").read_text()) >= 1
    if obstacle.is_dir():
        obstacle.rmdir()
    else:
        obstacle.unlink()
    run_report_tick(root, env)
    published = json.loads((root / "reports.json").read_text())
    if needs_warning:
        assert (root / "live-body").read_text().startswith(pipeline.VERIFICATION_WARNING)
    assert len(published) == 2
    assert "complete evidence " * 300 in published[-1]
    assert (root / "fixer-launches").read_text() == "1"
    if case == "mixed":
        wait_for_artifact(worktree / "completion.json")
        run_report_tick(root, env)
    else:
        assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    [archived] = (root / ".claude/worktrees/.harvest-evidence").glob("pr-7-*/result.json")
    assert archived.read_bytes() == source


def test_archive_move_failure_keeps_retry_counter_and_original_worktree(report_repo, original, report):
    root, env = report_repo
    prepare_fixer(root, env, original)
    install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
    run_report_tick(root, env)
    worktree = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(worktree)
    fail = root / "fail-comment"
    fail.touch()
    run_report_tick(root, env)
    counter = root / ".claude/worktrees/7-attempts"
    attempts = counter.read_text()
    [archive] = (root / ".claude/worktrees/.harvest-evidence").glob("pr-7-*")
    (archive / "scratch").mkdir()
    fail.unlink()
    run_report_tick(root, env)
    assert (worktree / "dispatch.json").exists()
    assert counter.read_text() == attempts
    assert (root / "label").read_text() == pipeline.LABEL_REVISED
    (archive / "scratch").rmdir()
    run_report_tick(root, env)
    assert (root / "fixer-launches").read_text() == "1"
    wait_for_artifact(worktree / "completion.json")
    run_report_tick(root, env)


def test_new_pushed_report_cannot_launch_rereview_without_exact_original(report_repo, original, revision):
    root, env = report_repo
    body = harvest_revision(original, revision)["rendered_report"]
    (root / "reports.json").write_text(json.dumps([body]))
    (root / "label").write_text(pipeline.LABEL_REVISED)
    run_report_tick(root, env)
    assert (root / "label").read_text() == pipeline.LABEL_REVISED
    assert not (root / ".claude/worktrees/pr-7/dispatch.json").exists()


@pytest.mark.parametrize("case", ["mixed", "no-change", "older"])
def test_reviewer_requires_the_controlled_fixer_handoff(report_repo, original, report, revision, path_report, case):
    root, env = report_repo
    base = env["LOOP_TEST_SHA"]
    if case == "no-change":
        original = review_at(report, base, base, "main")
    prepare_fixer(root, env, original, case=case)
    threshold = 3 if case == "mixed" else 2
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write(f"max_iterations={threshold}\n")
    followup = copy.deepcopy(path_report)
    followup["findings"][0]["explanation"] = "Fresh finding after recovery"
    install_reviewer_shim(root, env, followup)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    # Lose the latest comment between its successful post and re-review.
    # Retrying the label edit uses the original post receipt.
    failure = root / "fail-label"
    failure.touch()
    run_report_tick(root, env)
    failure.unlink()
    comments = root / "reports.json"
    review, latest = json.loads(comments.read_text())
    history = [review]
    if case == "mixed":
        # A rewrite returned to a previously reviewed head.
        history.insert(0, review_at(report, base, (root / "published-head").read_text(), "main"))
    if case == "older":
        revision["dispatch_id"] = "fix-7-publish-earlier"
        older = harvest_revision(original, revision, dispatch_id=revision["dispatch_id"], current_head="a" * 40)
        assert older["action"] == "recheck"
        history.append(older["rendered_report"])
    comments.write_text(json.dumps(history))
    run_report_tick(root, env)
    assert (root / "label").read_text() == pipeline.LABEL_REVISED
    assert not (work / "dispatch.json").exists()
    assert not (root / "reviewer-argv.json").exists()
    if case != "older":
        # Manually switching to the first-review label would reuse a posted token.
        (root / "label").write_text(pipeline.LABEL_IMPLEMENTED)
        run_report_tick(root, env)
        assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
        assert not (root / "reviewer-argv.json").exists()
        history = json.loads(comments.read_text())
        assert "already reviewed" in history[-1]
        (root / "label").write_text(pipeline.LABEL_REVISED)
    comments.write_text(json.dumps([*history, latest]))
    run_report_tick(root, env)
    wait_for_artifact(work / "completion.json")
    expected, _ = pipeline.latest_fixer_context([comment(latest)], trusted_author="test-owner")
    assert json.loads((work / "dispatch.json").read_text())["fix_round"] == expected
    argv = json.loads((root / "reviewer-argv.json").read_text())
    prompt = next(arg for arg in argv if "Review PR #7" in arg)
    assert latest in prompt and original in prompt
    assert (root / "fixer-launches").read_text() == "1"
    failure.touch()
    run_report_tick(root, env)
    posted = json.loads(comments.read_text())
    assert posted[:-2] == [*history, latest]
    review, notice = posted[-2:]
    assert review.startswith(pipeline.REVIEW_MARKER) and "Fresh finding after recovery" in review
    assert notice.startswith(pipeline.ITERATION_LIMIT_MARKER) and f"{threshold}/{threshold}" in notice
    failure.unlink()
    run_report_tick(root, env)
    assert json.loads(comments.read_text()) == posted
    assert pipeline.count_review_rounds([comment(text) for text in posted], trusted_author="test-owner") == threshold
    assert (root / "label").read_text() == pipeline.LABEL_MAX_ITERATIONS


@pytest.mark.parametrize("old_subject", ["feat: obsolete feature", "fix: fixture repair", "fix:  fixture repair"])
def test_message_only_fix_requires_a_real_correction(report_repo, original, report, old_subject):
    root, env = report_repo
    prepare_fixer(root, env, original)
    bare = root.parent / "remote.git"

    def git(*args):
        return subprocess.check_output([env["LOOP_TEST_GIT"], *args], cwd=root, text=True).strip()

    # Seed the writer's exact output tree as a nonempty PR. Distinct author
    # metadata makes even the identical message produce a different commit.
    (root / "feature").write_text("verified")
    git("add", "feature")
    body = "\n\nWhat:\nRepair\n\nWhy:\nEvidence"
    git("commit", "--author=Original <original@example.invalid>", "-m", old_subject + body)
    original_head = git("rev-parse", "HEAD")
    git("push", str(bare), "HEAD:refs/heads/fix")
    git("update-ref", "refs/remotes/origin/fix", original_head)
    env["LOOP_TEST_SHA"] = original_head
    owner = owner_path(root)
    owner.write_text(json.dumps({**json.loads(owner.read_text()), "head": original_head}))
    install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    candidate = git("-C", str(work), "rev-parse", "HEAD")
    assert candidate != original_head
    assert git("rev-parse", candidate + "^{tree}") == git("rev-parse", original_head + "^{tree}")
    run_report_tick(root, env)
    published = git("-C", str(bare), "rev-parse", "fix")
    if "obsolete" in old_subject:
        assert published == candidate
        assert git("log", "-1", "--format=%B", published) == "fix: fixture repair" + body
        wait_for_artifact(work / "completion.json")
        assert (root / "label").read_text() == pipeline.LABEL_REVIEWING
    else:
        assert published == original_head
        assert not (root / "published-head").exists()
        assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN


@pytest.mark.parametrize("reason", ["unmanaged", "outside-push", "protected"])
def test_fixer_requires_rewrite_permission_before_launch(report_repo, original, reason):
    root, env = report_repo
    prepare_fixer(root, env, original, managed=reason != "unmanaged")
    if reason == "outside-push":
        git = env["LOOP_TEST_GIT"]
        subprocess.run([git, "commit", "--allow-empty", "-m", "outside update"],
                       cwd=root, check=True, capture_output=True)
        subprocess.run([git, "push", env["LOOP_TEST_REMOTE"], "HEAD:refs/heads/fix"],
                       cwd=root, check=True, capture_output=True)
        head = subprocess.check_output([git, "rev-parse", "HEAD"], cwd=root, text=True).strip()
        (root / "published-head").write_text(head)
    if reason == "protected":
        (root / "protected").touch()
    run_report_tick(root, env)
    worktrees = root / ".claude/worktrees"
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    notice = json.loads((root / "reports.json").read_text())[-1]
    assert ("protected" if reason == "protected" else "pr-pipeline adopt pr:7") in notice
    assert not (root / "fixer-launches").exists()
    assert not (worktrees / "pr-7").exists()
    assert not (worktrees / ".tick-state/publication/fix-7.json").exists()
    if reason == "outside-push":
        assert json.loads(owner_path(root).read_text())["head"] == env["LOOP_TEST_SHA"]
        assert adopt_pr(root, env).returncode == 0
        assert json.loads(owner_path(root).read_text())["head"] == head
        assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN


def test_adopt_once_tracks_the_confirmed_pr_head(report_repo, path_review, path_report):
    root, env = report_repo
    prepare_fixer(root, env, path_review, managed=False, case="repeat", template=path_response(path_review))
    run_report_tick(root, env)
    held = (root / "reports.json").read_text()
    owner = owner_path(root)
    expected = {"repo": "example/loop", "remote": "origin", "pr": 7, "branch": "fix",
                "base": "main", "head": env["LOOP_TEST_SHA"], "managed": True}
    linked = root.parent / "linked"
    subprocess.run([env["LOOP_TEST_GIT"], "worktree", "add", "--detach", str(linked), "HEAD"],
                   cwd=root, check=True, capture_output=True)
    result = adopt_pr(linked, env)
    assert result.returncode == 0, result.stderr
    assert expected["head"] in result.stdout and "origin/fix" in result.stdout
    assert json.loads(owner.read_text()) == expected
    assert not (linked / ".claude").exists()
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    assert (root / "reports.json").read_text() == held
    assert not (root / "published-head").exists()
    assert not (root / "fixer-launches").exists()

    (root / "label").write_text(pipeline.LABEL_CHANGES_REQUESTED)
    run_report_tick(root, env)
    worktree = root / ".claude/worktrees/pr-7"
    for verdict in [path_report, dict(path_report, verdict="ready_for_human", findings=[])]:
        wait_for_engine_result(worktree)
        assert json.loads((worktree / "dispatch.json").read_text())["head_sha"] == expected["head"]
        install_reviewer_shim(root, env, verdict)
        run_report_tick(root, env)
        published = (root / "published-head").read_text()
        assert published != expected["head"]
        expected["head"] = published
        assert json.loads(owner.read_text()) == expected
        wait_for_artifact(worktree / "completion.json")
        if verdict is path_report:
            # Operator pruning after handoff leaves the publication receipt.
            archive = worktree.parent / ".harvest-evidence"
            archive.rename(root / "previous-archives")
        run_report_tick(root, env)
    assert (root / "fixer-launches").read_text() == "2"
    assert (root / "label").read_text() == pipeline.LABEL_READY_FOR_HUMAN


def test_adopt_respects_the_running_tick_lock(report_repo, original):
    import tick

    root, env = report_repo
    prepare_fixer(root, env, original, managed=False)
    with tick.TickLock(str(root / ".claude/worktrees/.tick.lock")):
        result = adopt_pr(root, env)
    assert result.returncode == tick.LOCK_HELD_EXIT_CODE and "running tick" in result.stderr
    assert not owner_path(root).exists()
    assert not (root / "published-head").exists()


@pytest.mark.parametrize("reason", ["protected", "active", "closed", "fork", "default", "other-author",
                                    "invalid-head", "wrong-pr", "no-config", "unreadable"])
def test_adopt_refuses_unsafe_or_unverified_pr_without_replacing_owner(report_repo, original, reason):
    root, env = report_repo
    prepare_fixer(root, env, original)
    owner = owner_path(root)
    previous = json.dumps({**json.loads(owner.read_text()), "head": "c" * 40})
    owner.write_text(previous)
    if reason == "protected":
        (root / "protected").touch()
    elif reason == "active":
        worktree = root / ".claude/worktrees/pr-7"
        worktree.mkdir()
        (worktree / "dispatch.json").touch()
    elif reason == "no-config":
        Path(env["PR_PIPELINE_CONFIG"]).write_text('[operator]\nlogin="test-owner"\n')
    else:
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        defect = {
            "closed": {"state": "CLOSED"}, "fork": {"isCrossRepository": True},
            "default": {"headRefName": "main"}, "other-author": {"author": {"login": "someone"}},
            "invalid-head": {"headRefOid": "invalid"}, "wrong-pr": {"number": 8},
            "unreadable": {"labels": None},
        }[reason]
        gh.write_text(gh.read_text().replace('if (root / "published-head").exists():',
                                             f'item.update({defect!r})\nif (root / "published-head").exists():'))
    result = adopt_pr(root, env)
    assert result.returncode != 0 and "adopt:" in result.stderr, result
    assert "Traceback" not in result.stderr
    assert owner.read_text() == previous
    assert (root / "label").read_text() == pipeline.LABEL_CHANGES_REQUESTED
    assert not (root / "published-head").exists()


@pytest.mark.parametrize("polls,late", [
    ([(0, 30)], False), ([(0, 30), (30, 30)], False),
    ([(0, 30), (55, 5), (60, 270), (330, 270)], False),
    pytest.param([(0, 30), (55, 5)], True, id="stale-before-comment"),
])
def test_stale_pr_head_waits_for_confirmation_across_ticks(report_repo, original, report, polls, late):
    root, env = report_repo
    prepare_fixer(root, env, original)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    marker = json.loads((work / "dispatch.json").read_text())
    owner = owner_path(root)
    receipt = owner.parent / "fix-7.json"
    install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
    env["LOOP_TEST_POST_PUSH_PR"] = json.dumps({"headRefOid": marker["head_sha"]})
    # Freeze only the controller's wall clock across fresh tick processes.
    start = int(time.time())
    (root.parent / "sitecustomize.py").write_text(
        'import os, sys, time\nif sys.argv[0].endswith("tick.py"):\n'
        '    time.time = lambda: int(os.environ["TICK_NOW"])\n')
    for elapsed, wake in polls:
        if late:
            # The first snapshot agrees, then the pre-write read goes stale.
            (root / "confirm-once").touch()
        tick = run_report_tick(root, dict(env, PYTHONPATH=str(root.parent), TICK_NOW=str(start + elapsed)))
        assert f"tick-cadence: next_wake={wake} stop=false" in tick.stderr
        assert "in_flight=0 queue=true quiescent=false" in tick.stderr
        assert (root / "label").read_text() == pipeline.LABEL_FIXING
        assert json.loads((root / "reports.json").read_text()) == [original]
        expected = (root / "published-head").read_text() if late else marker["head_sha"]
        assert json.loads(owner.read_text())["head"] == expected
        assert json.loads(receipt.read_text())["status"] == "published"
        assert json.loads(receipt.read_text())["stale_since"] == start
        assert not (work.parent / "7-attempts").exists()
        assert (work / "result.json").exists()
        assert not (root / "reviewer-argv.json").exists()

    del env["LOOP_TEST_POST_PUSH_PR"]
    run_report_tick(root, dict(env, PYTHONPATH=str(root.parent), TICK_NOW=str(start + elapsed + wake)))
    candidate = (root / "published-head").read_text()
    assert json.loads(owner.read_text())["head"] == candidate
    [push] = [json.loads(line) for line in (root / "pushes.jsonl").read_text().splitlines()]
    assert "--force-with-lease=refs/heads/fix:" + marker["head_sha"] in push
    assert (root / "fixer-launches").read_text() == "1"
    history = json.loads((root / "reports.json").read_text())
    assert len(history) == 2 and "re-review requested" in history[1]
    comments = [comment(text) for text in history]
    fix_round, summary = pipeline.latest_fixer_context(comments, trusted_author="test-owner")
    assert fix_round == "changed:" + pipeline.review_reports.digest(marker["dispatch_id"])
    assert pipeline.fixer_original_review(comments, summary, trusted_author="test-owner") == original
    wait_for_artifact(work / "completion.json")
    entries = [json.loads(line) for line in tick_log_text(root).splitlines() if line]
    [handoff] = [e for e in entries if e["action"] == "revision_handoff"]
    summaries = [e for e in entries if e["action"] == "engine_result_summary" and e["stage"] == "fix"]
    assert len(summaries) == (len(polls) + 1 if late else 1)
    assert handoff["dispatch_id"] == marker["dispatch_id"]
    assert handoff["details"]["head_sha"] == candidate
    for entry in summaries:
        assert entry["dispatch_id"] == marker["dispatch_id"]
        assert entry["details"]["harvest_action"] == "recheck"
        assert entry["details"]["usage"]["output_tokens"] == 19
    events = subprocess.run(["bash", str(Path(__file__).parents[2] / "status/events.sh"), "--json", "pr:7"],
                            cwd=root, env=env, text=True, capture_output=True, check=True, timeout=30)
    observed = [json.loads(line) for line in events.stdout.splitlines()]
    fixes = [event for event in observed if event["dispatch_id"] == marker["dispatch_id"]]
    assert sum(e["details"]["output_tokens"] for e in fixes if e["event"] == "result") == 19
    assert [e["event"] for e in fixes if e["event"].startswith("fixer_confirmation_")] == (
        (["fixer_confirmation_delayed"] if elapsed >= 60 else []) + ["fixer_confirmation_recovered"])


@pytest.mark.parametrize("change", ["git", "pr", "repo", "unreadable", "hold", "invalid-json", "invalid-time"])
def test_stale_pr_retry_requires_current_authority(report_repo, original, change):
    root, env = report_repo
    prepare_fixer(root, env, original)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    owner = owner_path(root)
    before = owner.read_bytes()
    stale = {"headRefOid": env["LOOP_TEST_SHA"]}
    env["LOOP_TEST_POST_PUSH_PR"] = json.dumps(stale)
    run_report_tick(root, env)
    assert (root / "label").read_text() == pipeline.LABEL_FIXING
    if change == "git":
        subprocess.run([env["LOOP_TEST_GIT"], "update-ref", "refs/heads/fix", competing_commit(root, env)],
                       cwd=env["LOOP_TEST_REMOTE"], check=True)
    elif change == "pr":
        stale["headRefOid"] = "c" * 40
    elif change == "repo":
        stale["headRepositoryOwner"] = {"login": "elsewhere"}
    elif change == "unreadable":
        stale["labels"] = None
    elif change == "invalid-json":
        env["LOOP_TEST_INVALID_CONFIRMATION"] = "1"
    elif change == "invalid-time":
        path = owner.parent / "fix-7.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "stale_since": True}))
    else:
        stale["labels"] = [{"name": pipeline.LABEL_NEEDS_HUMAN}]
    env["LOOP_TEST_POST_PUSH_PR"] = json.dumps(stale)
    tick = run_report_tick(root, env)
    assert "next_wake=30 " not in tick.stderr
    assert owner.read_bytes() == before
    assert json.loads((root / "reports.json").read_text()) == [original]
    assert (root / "label").read_text() == pipeline.LABEL_FIXING
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1
    assert not (work.parent / "7-attempts").exists()
    assert (work / "result.json").exists()
    assert not (root / "reviewer-argv.json").exists()


@pytest.mark.parametrize("fault", [
    "receipt-read", "head-read", "receipt-below-cap", "missing", "binding", "result", "candidate",
])
def test_published_fixer_requires_authority_before_replay(report_repo, original, report, fault):
    root, env = report_repo
    work, owner, receipt, candidate = publish_stale_fix(root, env, original, report)
    prior = 1 if fault == "receipt-below-cap" else pipeline.MAX_DISPATCH_ATTEMPTS
    attempts = work.parent / "7-attempts"
    attempts.write_text(str(prior))
    result = work / "result.json"
    if fault in {"receipt-read", "receipt-below-cap", "missing"}:
        receipt.rename(receipt.with_suffix(".saved"))
        if fault != "missing":
            receipt.mkdir()  # A real read error even when the tests run as root.
        if fault == "receipt-below-cap":
            (work / ".pr-body-revision.md").unlink()
    elif fault == "head-read":
        git = Path(env["PATH"].split(os.pathsep)[0]) / "git"
        git.write_text('''#!/bin/sh
if [ "$1" = -C ] && [ "${2##*/}" = pr-7 ] && [ "$3 $4" = "rev-parse HEAD" ]; then
    touch "$LOOP_TEST_ROOT/failed-head-read"
    exit 1
fi
''' + git.read_text())
    elif fault == "binding":
        state = json.loads(receipt.read_text())
        state["dispatch"]["dispatch_id"] = "other"
        receipt.write_text(json.dumps(state))
    elif fault == "result":
        result.write_text("{}")
    else:
        payload = json.loads(result.read_bytes())
        payload["structured_output"]["published_head"] = "d" * 40
        result.write_text(json.dumps(payload))

    before = {path: path.read_bytes() for path in (owner, work / "dispatch.json", result, receipt)
              if path.is_file()}
    other = competing_commit(root, env)
    subprocess.run([env["LOOP_TEST_GIT"], "update-ref", "refs/heads/fix", other, candidate],
                   cwd=env["LOOP_TEST_REMOTE"], check=True)
    tick = run_report_tick(root, dict(env, LOOP_TEST_POST_PUSH_PR=json.dumps({"headRefOid": env["LOOP_TEST_SHA"]})))
    if fault == "head-read":
        assert (root / "failed-head-read").exists()
    assert (root / "label").read_text() == pipeline.LABEL_FIXING
    assert attempts.read_text() == str(prior)
    assert not (work.parent / ".terminal/pr-7.json").exists()
    assert all(path.read_bytes() == data for path, data in before.items())
    if fault == "missing":
        assert not receipt.exists()
    elif receipt not in before:
        assert receipt.is_dir()
    assert (root / "live-body").read_text() == STALE_PR_BODY
    assert json.loads((root / "reports.json").read_text()) == [original]
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1
    assert (root / "fixer-launches").read_text() == "1"
    assert not (root / "reviewer-argv.json").exists()
    assert "next_wake=30 " not in tick.stderr
    assert tick_log_text(root).count('"fixer_confirmation_blocked"') == 1


@pytest.mark.parametrize("fault", [
    "git", "revoked", "rolled-back", "head", "repo", "read", "body", "edited", "failed-comment", "failed-label",
])
def test_published_fixer_rechecks_authority_after_confirmation(report_repo, original, report, fault):
    root, env = report_repo
    work, owner, receipt, candidate = publish_stale_fix(root, env, original, report)
    body = root / "live-body"
    source = (work / "result.json").read_bytes()
    published = receipt.read_bytes()

    # Earlier genuine write failures can leave the counter at its limit.
    attempts = work.parent / "7-attempts"
    attempts.write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS))
    if fault == "git":
        env["LOOP_TEST_OTHER"] = competing_commit(root, env)
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    write_peer(gh, LATE_PUBLICATION_FAULT + gh.read_text())
    tick = run_report_tick(root, dict(env, FAULT=fault, CANDIDATE=candidate, OLD_BODY=STALE_PR_BODY))
    assert (root / "fault-injected").exists()
    assert (root / "label").read_text() == pipeline.LABEL_FIXING
    assert body.read_text().strip() == (
        REVISED_PR_BODY if fault in {"revoked", "rolled-back", "failed-comment", "failed-label"} else STALE_PR_BODY
    ).strip()
    history = json.loads((root / "reports.json").read_text())
    assert history[0] == original
    assert len(history) == (2 if fault in {"rolled-back", "failed-label"} else 1)
    assert attempts.read_text() == str(pipeline.MAX_DISPATCH_ATTEMPTS)
    assert not (work.parent / ".terminal/pr-7.json").exists()
    assert (work / "result.json").read_bytes() == source
    assert receipt.read_bytes() == published
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1
    assert not (root / "reviewer-argv.json").exists()
    assert "next_wake=30 " not in tick.stderr
    actions = [json.loads(line)["action"] for line in tick_log_text(root).splitlines() if line]
    assert actions.count("fixer_confirmation_blocked") == 1
    assert "revision_handoff" not in actions and "fixer_confirmation_recovered" not in actions


@pytest.mark.parametrize("unreadable", [True, False])
def test_no_change_label_failure_needs_authority_for_a_cap_notice(report_repo, original, unreadable):
    root, env = report_repo
    prepare_fixer(root, env, original, case="no-change")
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    attempts = work.parent / "7-attempts"
    attempts.write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS))
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    write_peer(gh, '''
import os, sys
from pathlib import Path
failed = Path(os.environ["LOOP_TEST_ROOT"]) / "failed-edit"
if sys.argv[1:3] == ["pr", "edit"] and "ai:revised" in sys.argv:
    failed.touch()
    sys.exit(1)
if (failed.exists() and os.environ.get("BLOCK_READ") == "1"
        and sys.argv[1:3] == ["pr", "view"] and "--json" in sys.argv
        and "headRepositoryOwner" in sys.argv[sys.argv.index("--json") + 1]):
    sys.exit(1)
''' + gh.read_text())
    run_report_tick(root, dict(env, BLOCK_READ=str(int(unreadable))))
    assert (root / "failed-edit").exists()
    history = json.loads((root / "reports.json").read_text())
    assert len(history) == (2 if unreadable else 3)
    assert "re-review requested" in history[1]
    assert (root / "label").read_text() == (pipeline.LABEL_FIXING if unreadable else pipeline.LABEL_NEEDS_HUMAN)
    assert (work / "dispatch.json").exists() == unreadable
    assert attempts.exists() == unreadable
    assert not (work.parent / ".terminal/pr-7.json").exists()


def test_published_fixer_still_bounds_failed_writes_with_current_authority(report_repo, original):
    root, env = report_repo
    prepare_fixer(root, env, original)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    run_report_tick(root, dict(env, LOOP_TEST_POST_PUSH_PR=json.dumps({"headRefOid": env["LOOP_TEST_SHA"]})))
    (work.parent / "7-attempts").write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS))
    (root / "fail-comment").touch()
    run_report_tick(root, env)
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    assert "escalation_comment_failed" in tick_log_text(root)
    assert not (work / "dispatch.json").exists()


@pytest.mark.parametrize(("status", "empty", "paired"), [
    ("prepared", False, ""), ("published", True, ""),
    ("prepared", True, pipeline.LABEL_FIXING), ("published", False, pipeline.LABEL_REVISED),
])
def test_pickup_keeps_interrupted_fixer_until_its_report_returns(
    report_repo, original, report, status, empty, paired,
):
    root, env = report_repo
    if status == "prepared":
        prepare_fixer(root, env, original)
        run_report_tick(root, env)
        work = root / ".claude/worktrees/pr-7"
        wait_for_engine_result(work)
        install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
        interrupt_fixer_push(root, env)
        owner = owner_path(root)
        receipt = owner.parent / "fix-7.json"
    else:
        work, owner, receipt, _ = publish_stale_fix(root, env, original, report)

    assert json.loads(receipt.read_text())["status"] == status
    result = work / "result.json"
    original_report = result.read_bytes()
    if empty:
        result.write_bytes(b"")
    else:
        result.unlink()
    label = root / "label"
    labels = [paired, pipeline.LABEL_CHANGES_REQUESTED] if paired else [pipeline.LABEL_CHANGES_REQUESTED]
    label.write_text("\n".join(labels))
    attempts = work.parent / "7-attempts"
    attempts.write_text("1")
    before = {p: p.read_bytes() for p in (work / "dispatch.json", owner, receipt, attempts, label)}
    run_report_tick(root, dict(env, LOOP_TEST_POST_PUSH_PR=json.dumps({"headRefOid": env["LOOP_TEST_SHA"]})))
    assert not (work.parent / ".terminal/pr-7.json").exists()
    assert json.loads((root / "reports.json").read_text()) == [original]
    assert (root / "fixer-launches").read_text() == "1"
    assert all(p.is_file() and p.read_bytes() == data for p, data in before.items())
    assert result.exists() == empty
    if paired == pipeline.LABEL_REVISED:
        # A missing report cannot establish who owns the reviewer pickup.
        assert "fixer_confirmation_blocked" not in tick_log_text(root)
    else:
        assert "fixer_confirmation_blocked" in tick_log_text(root)

    result.write_bytes(original_report)
    if paired == pipeline.LABEL_REVISED:
        # The target label is already present. This edit only removes pickup.
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        write_peer(gh, """
import os, sys
from pathlib import Path
if sys.argv[1:6] == ["pr", "edit", "7", "--remove-label", "ai:changes-requested"]:
    label = Path(os.environ["LOOP_TEST_ROOT"]) / "label"
    label.write_text("\\n".join(x for x in label.read_text().splitlines() if x != "ai:changes-requested"))
    sys.exit(0)
""" + gh.read_text())
    run_report_tick(root, env)
    wait_for_artifact(work / "completion.json")
    assert len(json.loads((root / "reports.json").read_text())) == 2
    assert (root / "fixer-launches").read_text() == "1"
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1
    assert not attempts.exists()
    assert json.loads(owner.read_text())["head"] == json.loads(receipt.read_text())["candidate"]
    assert json.loads(receipt.read_text())["status"] == "published"


@pytest.mark.parametrize("damage", ["none", "wrong-dispatch", "missing", "rollback"])
def test_interrupted_push_resumes_from_remote_without_repeating_the_update(report_repo, original, report, damage):
    root, env = report_repo
    prepare_fixer(root, env, original)
    owner = owner_path(root)
    expected = json.loads(owner.read_text())
    run_report_tick(root, env)
    worktree = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(worktree)
    install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
    interrupt_fixer_push(root, env)
    receipt = owner.parent / "fix-7.json"
    prepared = json.loads(receipt.read_text())
    assert prepared["status"] == "prepared"
    assert json.loads(owner.read_text()) == expected
    assert prepared["candidate"] == (root / "published-head").read_text()
    assert json.loads((root / "reports.json").read_text()) == [original]
    if damage == "wrong-dispatch":
        prepared["dispatch"]["dispatch_id"] = "other"
        receipt.write_text(json.dumps(prepared))
    elif damage in {"missing", "rollback"}:
        receipt.unlink()
    if damage == "rollback":
        # Save a refusal at the candidate. A rollback then reaches both
        # Git and the full PR read, while the head-only snapshot still lags.
        interrupt_terminal_fixer(root, env)
        intent = worktree.parent / ".terminal/pr-7.json"
        saved = intent.read_bytes()
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        write_peer(gh, '''
import json, os, sys
if (os.environ.get("ROLLBACK") and sys.argv[1:3] == ["pr", "view"] and "--json" in sys.argv
        and "headRepositoryOwner" in sys.argv[sys.argv.index("--json") + 1]):
    os.environ["LOOP_TEST_POST_PUSH_PR"] = json.dumps({"headRefOid": os.environ["LOOP_TEST_SHA"]})
''' + gh.read_text())
        ref = [env["LOOP_TEST_GIT"], "update-ref", "refs/heads/fix"]
        subprocess.run([*ref, env["LOOP_TEST_SHA"]], cwd=env["LOOP_TEST_REMOTE"], check=True)
        run_report_tick(root, dict(env, ROLLBACK="1"))
        assert json.loads((root / "reports.json").read_text()) == [original]
        assert (root / "label").read_text() == pipeline.LABEL_FIXING
        assert intent.read_bytes() == saved and owner.exists()
        subprocess.run([*ref, prepared["candidate"]], cwd=env["LOOP_TEST_REMOTE"], check=True)
    run_report_tick(root, env)
    if damage == "rollback":
        assert json.loads((root / "reports.json").read_text()) == [original, json.loads(saved)["comment_body"]]
        assert not intent.exists()
    if damage != "none":
        assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
        assert json.loads(owner.read_text()) == expected
        assert not (root / "reviewer-argv.json").exists()
        return
    assert json.loads(receipt.read_text()) == {**prepared, "status": "published"}
    assert json.loads(owner.read_text()) == {**expected, "head": prepared["candidate"]}
    assert (root / "fixer-launches").read_text() == "1"
    assert len(json.loads((root / "reports.json").read_text())) == 2
    wait_for_artifact(worktree / "completion.json")
    run_report_tick(root, env)
    history = json.loads((root / "reports.json").read_text())
    assert pipeline.count_review_rounds([comment(text) for text in history], trusted_author="test-owner") == 2


@pytest.mark.parametrize("defect", ["protected", "missing", "takeover", "drift", "invalid-receipt", "missing-receipt"])
def test_failed_publication_cannot_request_review(report_repo, original, defect):
    root, env = report_repo
    prepare_fixer(root, env, original)
    run_report_tick(root, env)
    worktree = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(worktree)
    if defect in {"missing", "takeover"}:
        owner_path(root).unlink()
    if defect == "takeover":
        (root / "review-takeover").write_text("after-comment")
    if defect == "protected":
        (root / "protected").touch()
    if defect == "drift":
        # The branch now names exactly the candidate but no push was prepared.
        head = subprocess.check_output([env["LOOP_TEST_GIT"], "rev-parse", "HEAD"], cwd=worktree, text=True).strip()
        subprocess.run([env["LOOP_TEST_GIT"], "push", str(root.parent / "remote.git"), "HEAD:refs/heads/fix"],
                       cwd=worktree, check=True, capture_output=True)
        (root / "published-head").write_text(head)
    if defect in {"invalid-receipt", "missing-receipt"}:
        path = owner_path(root).parent / "fix-7.json"
        if defect == "missing-receipt":
            path.unlink()
        else:
            path.write_text(json.dumps({**json.loads(path.read_text()), "status": "published", "candidate": "c" * 40}))
    run_report_tick(root, env)
    assert (root / "published-head").exists() == (defect == "drift")
    comments = json.loads((root / "reports.json").read_text())
    assert len(comments) == 2 and "re-review requested" not in comments[-1]
    if defect == "takeover":
        assert (root / "label").read_text() == pipeline.LABEL_REVIEWING
        assert (worktree / "dispatch.json").exists()
        run_report_tick(root, env)  # Resume the terminal intent under the successor's label.
        assert (root / "label").read_text() == pipeline.LABEL_REVIEWING
        assert '"--remove-label", "ai:reviewing"' not in (root / "calls.jsonl").read_text()
        assert json.loads((root / "reports.json").read_text()) == comments
        assert not (worktree / "dispatch.json").exists()
    else:
        assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    assert not (root / "reviewer-argv.json").exists()


@pytest.mark.parametrize("engine", ["claude", "claude-ds"])
def test_fixer_cannot_substitute_codex_for_dispatched_adapter(report_repo, original, engine):
    root, env = report_repo
    prepare_fixer(root, env, original, engine=engine)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    result = work / "result.json"
    payload = json.loads(result.read_text())
    payload.update(engine="codex", engine_exit_status=0, turn_completed=True,
                   claude_exit_status=1 if engine == "claude" else 0)
    result.write_text(json.dumps(payload))
    run_report_tick(root, env)
    assert not (root / "published-head").exists()
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    assert not (root / "reviewer-argv.json").exists()


@pytest.mark.parametrize("change", ["head", "hold", "before-push", "after-push", "after-comment", "no-change"])
def test_late_authority_change_prevents_stale_fixer_publication(report_repo, original, change):
    root, env = report_repo
    prepare_fixer(root, env, original, case="no-change" if change == "no-change" else "mixed")
    run_report_tick(root, env)
    worktree = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(worktree)
    takeover = change not in {"head", "hold"}
    if takeover:
        (root / "review-takeover").write_text("before-push" if change == "no-change" else change)
    else:
        (root / f"late-{change}").touch()
    run_report_tick(root, env)
    if takeover:
        assert (root / "published-head").exists() == (change in {"after-push", "after-comment"})
        assert '"--remove-label", "ai:reviewing"' not in (root / "calls.jsonl").read_text()
        assert (root / "label").read_text() == pipeline.LABEL_REVIEWING
    comments = json.loads((root / "reports.json").read_text())
    assert comments[0] == original
    assert len(comments) == (2 if change == "after-comment" else 1)
    assert (worktree / "dispatch.json").exists()


def test_fixer_cli_uses_pinned_protocol_and_full_finding_snapshot(tmp_path, original, revision):
    head = revision["pinned_head"]
    result = tmp_path / "result.json"
    result.write_text(json.dumps({"report_protocol_version": 2, "is_error": False,
                                 "claude_exit_status": 0, "result": json.dumps(revision)}))
    snapshot = tmp_path / "handoff.json"
    snapshot.write_text(json.dumps(pipeline.review_reports.handoff(original)))
    proc = subprocess.run([sys.executable, pipeline.__file__, "harvest-fix", "--result", str(result),
                           "--engine", "claude-ds",
                           "--report-protocol-version", "2", "--review-handoff", str(snapshot),
                           "--dispatch-id", revision["dispatch_id"], "--pinned-head", revision["pinned_head"],
                           "--current-head", head,
                           "--review-sha256", pipeline.review_reports.digest(original)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    decision = json.loads(proc.stdout)
    assert decision["action"] == "recheck"
    assert revision["revision_summary"] in decision["rendered_report"]
    assert decision["candidate"] == revision["published_head"]
    assert not decision["post_comment"] and not decision["label"]
    assert "comment_body" not in decision


@pytest.mark.parametrize("case", ["unresolved", "refused"])
def test_failed_fixer_escalation_post_keeps_the_exact_response_at_the_cap(
    report_repo, original, concise_report, case,
):
    root, env = report_repo
    prepare_fixer(root, env, original, case=case, template=concise_report)
    live = root / "live-body"
    live.write_text(STALE_PR_BODY)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    authored = json.loads((work / "result.json").read_text())["structured_output"]
    attempts = work.parent / "7-attempts"
    intent = work.parent / ".terminal/pr-7.json"
    if case == "refused":
        (work / ".pr-body-revision.md").write_text(fixer_revision_file(
            REVISED_PR_BODY, dispatch_id=authored["dispatch_id"], head=authored["published_head"]))
        (root / "protected").touch()
        # A previous failed post must resume from the recorded escalation.
        attempts.write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS - 1))
        (root / "fail-comment").touch()
        run_report_tick(root, env)
        assert json.loads(intent.read_text())["kind"] == "escalate"
        assert attempts.read_text() == str(pipeline.MAX_DISPATCH_ATTEMPTS)
        (root / "fail-comment").unlink()
    else:
        attempts.write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS))
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    write_peer(gh, '''
import os, sys
from pathlib import Path
first = Path(os.environ["LOOP_TEST_ROOT"]) / "first-attempt"
if sys.argv[1:3] == ["pr", "comment"] and not first.exists():
    first.write_bytes(Path(sys.argv[sys.argv.index("--body-file") + 1]).read_bytes())
    sys.exit(1)
''' + gh.read_text())
    (root / "fail-label").touch()
    run_report_tick(root, env)
    _, posted = json.loads((root / "reports.json").read_text())
    expected = (root / "first-attempt").read_text()
    assert authored["test_evidence"] in expected
    assert all(f["reference"] in expected and f["evidence"] in expected for f in authored["findings"])
    assert ("protected" in expected) == (case == "refused")
    assert ("PR body: left unchanged" in expected) == (case == "refused")
    assert posted == expected and live.read_text() == STALE_PR_BODY
    [archived] = (work.parent / ".harvest-evidence").glob("pr-7-*/fix-rendered.md")
    assert archived.read_text() == posted == json.loads(intent.read_text())["comment_body"]
    assert attempts.read_text() == str(pipeline.MAX_DISPATCH_ATTEMPTS)
    (root / "fail-label").unlink()
    run_report_tick(root, env)
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    assert json.loads((root / "reports.json").read_text()) == [original, posted]
    assert not intent.exists() and not attempts.exists()
    assert not (root / "published-head").exists() and not (root / "reviewer-argv.json").exists()


@pytest.mark.parametrize("fault", ["dirty", "unreadable-ref", "invalid-result"])
def test_prepared_fix_needs_confirmation_before_any_terminal_decision(report_repo, original, report, fault):
    root, env = report_repo
    prepare_fixer(root, env, original)
    (root / "live-body").write_text(STALE_PR_BODY)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    source = (work / "result.json").read_bytes()
    candidate = json.loads(source)["structured_output"]["published_head"]
    attempts = work.parent / "7-attempts"
    attempts.write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS))
    owner = owner_path(root)
    original_owner = owner.read_bytes()
    receipt = owner.parent / "fix-7.json"
    # Git accepts the update but its confirmation read fails. GitHub lags behind.
    fail_git_command(env, "ls-remote --refs origin refs/heads/fix", fault="after-push")
    run_report_tick(root, env)
    prepared = receipt.read_bytes()
    assert json.loads(prepared)["status"] == "prepared"
    assert (root / "published-head").read_text() == candidate
    del env["FAIL_COMMAND"]
    if fault == "dirty":
        (work / "feature").write_text("dirty")
    elif fault == "unreadable-ref":
        git = Path(env["PATH"].split(os.pathsep)[0]) / "git"
        git.write_text('''#!/bin/sh
if [ "$*" = "ls-remote --refs origin refs/heads/fix" ] && [ -f "$LOOP_TEST_ROOT/fault-injected" ]; then
    printf "invalid"
    exit 0
fi
''' + git.read_text())
    else:
        (work / "result.json").write_text("{}")
    run_report_tick(root, dict(env, LOOP_TEST_POST_PUSH_PR=json.dumps({"headRefOid": env["LOOP_TEST_SHA"]})))
    assert (root / "label").read_text() == pipeline.LABEL_FIXING
    assert owner.read_bytes() == original_owner and receipt.read_bytes() == prepared
    assert json.loads((root / "reports.json").read_text()) == [original]
    assert (root / "live-body").read_text() == STALE_PR_BODY
    assert not (work.parent / ".terminal/pr-7.json").exists()
    assert attempts.read_text() == str(pipeline.MAX_DISPATCH_ATTEMPTS)
    assert (work / "dispatch.json").exists() and not (root / "reviewer-argv.json").exists()
    assert tick_log_text(root).count('"fixer_confirmation_blocked"') == 2

    (root / "fault-injected").unlink()
    (work / "feature").write_text("verified")
    (work / "result.json").write_bytes(source)
    install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
    run_report_tick(root, env)
    assert json.loads(receipt.read_text())["status"] == "published"
    assert json.loads(owner.read_text())["head"] == candidate
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1
    assert "re-review requested" in json.loads((root / "reports.json").read_text())[-1]
    wait_for_artifact(work / "completion.json")


@pytest.mark.parametrize("status", ["prepared", "published"])
def test_tick_reconciles_accepted_fix_when_owner_edit_makes_reply_oversize(
    report_repo, original, concise_report, status,
):
    root, env = report_repo
    concise_report["test_evidence"] = "界" * 20_000
    prepare_fixer(root, env, original, template=concise_report)
    live = root / "live-body"
    live.write_text(STALE_PR_BODY)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    source = (work / "result.json").read_bytes()
    report = json.loads(source)["structured_output"]
    head = report["published_head"]
    (work / ".pr-body-revision.md").write_text(fixer_revision_file(
        REVISED_PR_BODY, dispatch_id=report["dispatch_id"], head=head))
    owner = owner_path(root)
    receipt = owner.parent / "fix-7.json"
    stale = dict(env, LOOP_TEST_POST_PUSH_PR=json.dumps({"headRefOid": env["LOOP_TEST_SHA"]}))
    if status == "prepared":
        interrupt_fixer_push(root, env)
    else:
        run_report_tick(root, stale)
    assert json.loads(receipt.read_text())["status"] == status
    assert (root / "published-head").read_text() == head

    # The proposal fit while the test list was moving into the replacement.
    # The same result must now include the evidence in its fallback comment.
    edited = STALE_PR_BODY + "\nOwner correction."
    live.write_text(edited)
    if status == "prepared":
        # The PR read used to classify the body can lag the full confirmation.
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        write_peer(gh, '''
import json, os, sys
if "headRefOid,body" in sys.argv:
    os.environ["LOOP_TEST_POST_PUSH_PR"] = json.dumps({"headRefOid": os.environ["LOOP_TEST_SHA"]})
''' + gh.read_text())
    else:
        for snapshot in (stale, dict(env, LOOP_TEST_POST_PUSH_PR=json.dumps({"headRefOid": "c" * 40}))):
            run_report_tick(root, snapshot)
            assert json.loads(owner.read_text())["head"] == env["LOOP_TEST_SHA"]
            assert json.loads((root / "reports.json").read_text()) == [original]
            assert (root / "label").read_text() == pipeline.LABEL_FIXING
            assert not (work.parent / ".terminal/pr-7.json").exists()
        (root / "fail-comment").touch()
    run_report_tick(root, env)
    assert json.loads(owner.read_text())["head"] == head
    assert json.loads(receipt.read_text())["status"] == "published"
    if status == "published":
        pending = work.parent / ".terminal/pr-7.json"
        saved = json.loads(pending.read_text())["comment_body"]
        assert json.loads((root / "reports.json").read_text()) == [original]
        (root / "fail-comment").unlink()
        run_report_tick(root, env)
        assert not pending.exists() and json.loads((root / "reports.json").read_text())[-1] == saved
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    _, notice = json.loads((root / "reports.json").read_text())
    assert head in notice and "operator recovery" in notice
    assert pipeline.review_reports.within_limit(notice)
    archive = work.parent / ".harvest-evidence" / f"pr-7-{report['dispatch_id']}"
    assert (archive / "result.json").read_bytes() == source
    rendered = (archive / "fix-rendered.md").read_text()
    assert not pipeline.review_reports.within_limit(rendered)
    assert rendered.count(report["test_evidence"]) == 1
    manifest = json.loads((archive / "fix-manifest.json").read_text())
    assert manifest["published_head"] == head and manifest["outcome"] == "escalate"
    assert manifest["rendered_sha256"] == pipeline.review_reports.digest(rendered)
    assert live.read_text() == edited and (root / "fixer-launches").read_text() == "1"
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1
    assert not work.exists() and not (root / "reviewer-argv.json").exists()


@pytest.mark.parametrize("scenario", ["replace", "concurrent-edit", "refused", "refused-archive"])
def test_tick_routes_revision_evidence_after_body_check(
    report_repo, original, report, concise_report, scenario,
):
    root, env = report_repo
    prepare_fixer(root, env, original, template=concise_report)
    live = root / "live-body"
    initial = STALE_PR_BODY + "\n## Test coverage\nRevision 1, at an old head."
    live.write_text(initial)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    authored = json.loads((work / "result.json").read_text())["structured_output"]
    replacement = REVISED_PR_BODY.split("## Test coverage")[0] + (
        f"## Test coverage\nProved at: {authored['published_head']}\n"
        f"### New and changed tests\n{authored['test_evidence']}\n\n"
        "## Test plan\nNo manual checks remain."
    )
    (work / ".pr-body-revision.md").write_text(fixer_revision_file(
        replacement, dispatch_id=authored["dispatch_id"], head=authored["published_head"]))
    install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
    edited = STALE_PR_BODY + "\nOwner correction."
    if scenario == "concurrent-edit":
        live.write_text(edited)
    elif scenario.startswith("refused"):
        hook = Path(env["LOOP_TEST_REMOTE"]) / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
    if scenario == "refused-archive":
        (work.parent / "7-attempts").write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS))
        run_with_archive_fault(root, env, "initial")
    else:
        run_report_tick(root, env)
    comment = json.loads((root / "reports.json").read_text())[-1]
    if scenario.startswith("refused"):
        assert not (root / "published-head").exists() and live.read_text() == initial
        assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
        assert "Git rejected publication" in comment
        if scenario == "refused-archive":
            assert comment.startswith(pipeline.ESCALATION_MARKER) and "archive" in comment
        else:
            assert "PR body: left unchanged" in comment
        [archived] = (root / ".claude/worktrees/.harvest-evidence").glob("pr-7-*/fix-rendered.md")
        assert archived.read_text() == comment
    else:
        assert (root / "published-head").read_text() == authored["published_head"]
        if scenario == "concurrent-edit":
            assert live.read_text() == edited and "edited while the fixer ran" in comment
        else:
            assert live.read_text().strip() == replacement
        wait_for_artifact(work / "completion.json")
    assert ("PR body: replaced" in comment) is (scenario == "replace")
    assert comment.count(authored["test_evidence"]) == (0 if scenario == "replace" else 1)
    assert "Proved at:" not in comment and "No exceptions." not in comment
    for finding in authored["findings"]:
        response = comment.split("### " + finding["reference"], 1)[1].split("\n##", 1)[0]
        for field in ("assessment", "disposition", "evidence", "change"):
            assert finding[field] in response
        assert ("](#new-and-changed-tests)" in response) is (scenario == "replace")


@pytest.mark.parametrize("fault", ["remote", "candidate", "body-head", "no-change", "prepare-receipt"])
def test_tick_keeps_fixer_evidence_on_prepublication_failure(
    report_repo, original, concise_report, fault,
):
    root, env = report_repo
    case = "no-change" if fault == "no-change" else "mixed"
    prepare_fixer(root, env, original, case=case, template=None if case == "no-change" else concise_report)
    live = root / "live-body"
    live.write_text(STALE_PR_BODY)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    source = (work / "result.json").read_bytes()
    report = json.loads(source)["structured_output"]
    head = report["published_head"]
    if case != "no-change":
        (work / ".pr-body-revision.md").write_text(fixer_revision_file(
            REVISED_PR_BODY, dispatch_id=report["dispatch_id"], head=head))
    if fault == "candidate":
        live.write_text(STALE_PR_BODY + "\nOwner correction.")
    before = live.read_text()
    if fault == "prepare-receipt":
        fail_receipt_write(root, env)
    else:
        fail_git_command(env, {
            "remote": "ls-remote --refs origin refs/heads/fix",
            "candidate": f"--no-replace-objects cat-file commit {head}",
            "body-head": f"-C {work} rev-parse HEAD",
            "no-change": f"-C {work} write-tree",
        }[fault])
    attempts = work.parent / "7-attempts"
    intent = work.parent / ".terminal/pr-7.json"
    if fault == "remote":
        attempts.write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS - 1))
        run_report_tick(root, env)
        assert attempts.read_text() == str(pipeline.MAX_DISPATCH_ATTEMPTS)
        assert not intent.exists() and json.loads((root / "reports.json").read_text()) == [original]
    else:
        attempts.write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS))
    (root / "fail-label").touch()
    run_report_tick(root, env)
    assert (root / "fault-injected").exists()
    assert json.loads((owner_path(root).parent / "fix-7.json").read_text())["status"] == "pending"
    assert not (root / "published-head").exists() and live.read_text() == before
    _, posted = json.loads((root / "reports.json").read_text())
    assert posted.startswith(pipeline.ESCALATION_MARKER)
    assert all(f["reference"] in posted and f["evidence"] in posted for f in report["findings"])
    assert "Could not prepare the fixer revision for publication." in posted
    assert posted.count(report.get("test_evidence", report["verification"])) == 1
    assert ("edited while the fixer ran" in posted) is (fault == "candidate")
    assert "PR body: replaced" not in posted and "re-review requested" not in posted
    assert "#new-and-changed-tests" not in posted and "pr-pipeline:changed" not in posted
    assert f"→ `{report['pinned_head']}`" in posted
    assert json.loads(intent.read_text()) == {
        "dispatch_id": report["dispatch_id"], "stage": "fix", "kind": "cap",
        "label": pipeline.LABEL_NEEDS_HUMAN, "failures": pipeline.MAX_DISPATCH_ATTEMPTS + 1,
        "comment_body": posted,
    }
    [archive] = (work.parent / ".harvest-evidence").glob("pr-7-*")
    assert (archive / "fix-rendered.md").read_text() == posted
    assert (archive / "result.json").read_bytes() == source
    saved = json.loads((archive / "fix-manifest.json").read_text())
    assert saved["outcome"] == "escalate" and saved["published_head"] == report["pinned_head"]
    assert saved["source_sha256"] == pipeline.review_reports.digest(source.decode())
    assert saved["rendered_sha256"] == pipeline.review_reports.digest(posted)
    assert not saved["validation_reason"]
    (root / "fail-label").unlink()
    run_report_tick(root, env)
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    assert json.loads((root / "reports.json").read_text()) == [original, posted]
    assert not intent.exists() and not attempts.exists() and not (root / "published-head").exists()


@pytest.mark.parametrize("fault", ["after-push", "takeover"])
def test_tick_blocks_fixer_cap_without_publication_authority(report_repo, original, report, fault):
    root, env = report_repo
    prepare_fixer(root, env, original)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    source = (work / "result.json").read_bytes()
    attempts = work.parent / "7-attempts"
    attempts.write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS))
    owner = owner_path(root)
    before = owner.read_bytes()
    receipt = owner.parent / "fix-7.json"
    fail_git_command(env, "ls-remote --refs origin refs/heads/fix", fault=fault)
    run_report_tick(root, env)
    assert (root / "fault-injected").exists()
    assert json.loads((root / "reports.json").read_text()) == [original]
    assert not (work.parent / ".terminal/pr-7.json").exists()
    assert attempts.read_text() == str(pipeline.MAX_DISPATCH_ATTEMPTS)
    assert (work / "dispatch.json").exists() and (work / "result.json").read_bytes() == source
    assert owner.read_bytes() == before
    if fault == "takeover":
        assert (root / "label").read_text() == pipeline.LABEL_REVIEWING
        assert json.loads(receipt.read_text())["status"] == "pending"
        assert not (root / "published-head").exists()
        return
    assert json.loads(receipt.read_text())["status"] == "prepared"
    assert (root / "label").read_text() == pipeline.LABEL_FIXING
    install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
    del env["FAIL_COMMAND"]
    run_report_tick(root, env)
    assert json.loads(receipt.read_text())["status"] == "published"
    assert len((root / "pushes.jsonl").read_text().splitlines()) == 1
    assert "re-review requested" in json.loads((root / "reports.json").read_text())[-1]
    wait_for_artifact(work / "completion.json")


@pytest.mark.parametrize("scenario", ["missing", "hidden", "visible", "edit-failed", "oversize"])
def test_tick_keeps_fixer_evidence_when_body_update_is_blocked(
    report_repo, original, report, concise_report, scenario,
):
    root, env = report_repo
    if scenario != "hidden":
        config = Path(env["PR_PIPELINE_CONFIG"])
        config.write_text(config.read_text().replace('["python -m pytest:*"]', '[]'))
        concise_report["verification_waiver"] = pipeline.VERIFICATION_WAIVER
    if scenario == "oversize":
        # A ready replacement keeps this text out of the original comment.
        concise_report["test_evidence"] = "界" * 20_000
    prepare_fixer(root, env, original, template=concise_report)
    live = root / "live-body"
    live.write_text(STALE_PR_BODY)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    authored = json.loads((work / "result.json").read_text())["structured_output"]
    head = authored["published_head"]
    (work / ".pr-body-revision.md").write_text(fixer_revision_file(
        REVISED_PR_BODY, dispatch_id=authored["dispatch_id"],
        head="f" * 40 if scenario == "hidden" else head))
    install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
    edited = STALE_PR_BODY + "\nOwner correction."
    if scenario == "visible":
        edited = pipeline.with_verification_warning(edited, required=True)
    elif scenario == "hidden":
        edited += "\n<!-- " + pipeline.VERIFICATION_WARNING + " -->"
    elif scenario in {"edit-failed", "oversize"}:
        edited = STALE_PR_BODY
        (root / "fail-body").touch()
    live.write_text(edited)
    attempts = work.parent / "7-attempts"
    if scenario == "missing":
        attempts.write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS - 1))
        run_report_tick(root, env)
        assert json.loads((root / "reports.json").read_text()) == [original]
        assert attempts.read_text() == str(pipeline.MAX_DISPATCH_ATTEMPTS)
        assert (root / "label").read_text() == pipeline.LABEL_FIXING
        (root / "fail-label").touch()
    else:
        attempts.write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS))
    run_report_tick(root, env)
    assert live.read_text() == edited and (root / "published-head").read_text() == head
    _, posted = json.loads((root / "reports.json").read_text())
    [archive] = (work.parent / ".harvest-evidence").glob("pr-7-*/fix-rendered.md")
    rendered = archive.read_text()
    assert rendered.count(authored["test_evidence"]) == 1
    for finding in authored["findings"]:
        response = rendered.split("### " + finding["reference"], 1)[1].split("\n##", 1)[0]
        for field in ("assessment", "disposition", "evidence", "change"):
            assert finding[field] in response
    assert "#new-and-changed-tests" not in rendered and "PR body: replaced" not in rendered
    if scenario != "hidden":
        assert pipeline.VERIFICATION_WAIVER in rendered
    assert pipeline.review_reports.within_limit(posted)
    if scenario == "oversize":
        assert "operator recovery" in posted and "## Response to each finding" not in posted
    else:
        assert rendered == posted
    if scenario == "visible":
        assert "re-review requested" in posted and "edited while the fixer ran" in posted
        wait_for_artifact(work / "completion.json")
        return
    assert pipeline.ESCALATION_MARKER in posted and pipeline.LABEL_NEEDS_HUMAN in posted
    assert "re-review requested" not in posted and "pr-pipeline:changed" not in posted
    assert head in posted and f"Attempts: {pipeline.MAX_DISPATCH_ATTEMPTS + 1}" in posted
    if scenario in {"missing", "hidden"}:
        assert "warning" in posted
        assert ("edited while" if scenario == "missing" else "expected revision head") in posted
    manifest = json.loads(archive.with_name("fix-manifest.json").read_text())
    assert manifest["outcome"] == "escalate"
    assert manifest["rendered_sha256"] == pipeline.review_reports.digest(rendered)
    assert bool(manifest["validation_reason"]) == (scenario == "oversize")
    intent = work.parent / ".terminal/pr-7.json"
    if scenario == "missing":
        saved = json.loads(intent.read_text())
        assert saved["kind"] == "cap" and saved["comment_body"] == posted
        assert (root / "label").read_text() == pipeline.LABEL_FIXING
        (root / "fail-label").unlink()
        run_report_tick(root, env)
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    assert json.loads((root / "reports.json").read_text()) == [original, posted]
    assert live.read_text() == edited and (root / "fixer-launches").read_text() == "1"
    assert not intent.exists() and not attempts.exists()


@pytest.mark.parametrize("fault", ["initial", "persistent", "terminal", "missing-manifest"])
def test_tick_requires_current_fixer_archive_before_cap(
    report_repo, original, concise_report, fault,
):
    root, env = report_repo
    config = Path(env["PR_PIPELINE_CONFIG"])
    config.write_text(config.read_text().replace('["python -m pytest:*"]', '[]'))
    concise_report["verification_waiver"] = pipeline.VERIFICATION_WAIVER
    prepare_fixer(root, env, original, template=concise_report)
    live = root / "live-body"
    live.write_text(STALE_PR_BODY)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    source = (work / "result.json").read_bytes()
    report = json.loads(source)["structured_output"]
    head = report["published_head"]
    (work / ".pr-body-revision.md").write_text(fixer_revision_file(
        REVISED_PR_BODY, dispatch_id=report["dispatch_id"], head=head))

    # A conflict without the required warning leaves a prepared recheck.
    edited = STALE_PR_BODY + "\nOwner correction."
    live.write_text(edited)
    attempts = work.parent / "7-attempts"
    attempts.write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS - 1))
    run_report_tick(root, env)
    [archive] = (work.parent / ".harvest-evidence").glob("pr-7-*")
    assert (archive / ".prepared").exists()
    manifest = archive / "fix-manifest.json"
    assert json.loads(manifest.read_text())["outcome"] == "recheck"
    assert (root / "published-head").read_text() == head

    (root / "fail-label").touch()
    run_with_archive_fault(root, env, fault)
    intent = work.parent / ".terminal/pr-7.json"
    if fault != "initial":
        assert not intent.exists()
        assert json.loads((root / "reports.json").read_text()) == [original]
        assert (root / "label").read_text() == pipeline.LABEL_FIXING
        assert attempts.read_text() == str(pipeline.MAX_DISPATCH_ATTEMPTS)
        assert (work / "dispatch.json").exists() and (work / "result.json").read_bytes() == source
        run_report_tick(root, env)
    _, posted = json.loads((root / "reports.json").read_text())
    assert report["test_evidence"] in posted
    assert all(f["reference"] in posted for f in report["findings"])
    assert posted.startswith(pipeline.ESCALATION_MARKER)
    assert ("archive" if fault == "initial" else "warning") in posted
    assert "re-review requested" not in posted and "PR body: replaced" not in posted
    assert posted == json.loads(intent.read_text())["comment_body"]
    assert posted == (archive / "fix-rendered.md").read_text()
    saved = json.loads(manifest.read_text())
    assert saved["outcome"] == "escalate" and saved["published_head"] == head
    assert saved["rendered_sha256"] == pipeline.review_reports.digest(posted)
    (root / "fail-label").unlink()
    run_report_tick(root, env)
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    assert json.loads((root / "reports.json").read_text()) == [original, posted]
    assert live.read_text() == edited and (root / "fixer-launches").read_text() == "1"
    assert not intent.exists() and not attempts.exists()


@pytest.mark.parametrize("engine", ["claude", "claude-ds", "codex"])
def test_real_fixer_launch_pins_protocol_through_adapter_and_reviewer_handoff(report_repo, original, report, engine):
    root, env = report_repo
    prepare_fixer(root, env, original, engine=engine)
    # Revise a line beyond the inline limit using this dispatch's own marker.
    body = REVISED_PR_BODY + "\n## Additional context\n\n" + "Evidence line.\n" * 1500 + "Stale tail."
    replacement = body.replace("Stale tail.", "Updated tail.")
    (root / "live-body").write_text(body)
    followup = dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[])
    if engine == "codex":
        install_codex_fixer(env)
    run_report_tick(root, env)
    worktree = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(worktree)
    marker = json.loads((worktree / "dispatch.json").read_text())
    result = json.loads((worktree / "result.json").read_text())
    assert marker["report_protocol_version"] == result["report_protocol_version"] == 2
    fixer_argv = json.loads((root / "fixer-argv.json").read_text())
    if engine == "codex":
        assert "report_transport" not in marker and "--approve-for-me" in fixer_argv
        authored = json.loads(result["result"])
    else:
        assert marker["report_transport"] == pipeline.fixer_reports.STRUCTURED_TRANSPORT
        assert json.loads(fixer_argv[fixer_argv.index("--json-schema") + 1]) == pipeline.fixer_reports.schema(2)
        authored = result["structured_output"]
    assert authored["dispatch_id"] == marker["dispatch_id"]
    assert not (root / "published-head").exists()
    (worktree / ".pr-body-revision.md").write_text(fixer_revision_file(
        replacement, dispatch_id=marker["dispatch_id"], head=authored["published_head"]))
    install_reviewer_shim(root, env, followup)
    assert marker["engine"] == engine
    assert marker["review_handoff"] == pipeline.review_reports.handoff(original)
    assert "definition-of-done" in (worktree / "prompt.txt").read_text()
    run_report_tick(root, env)
    published = json.loads((root / "reports.json").read_text())
    assert (root / "published-head").read_text() == authored["published_head"]
    assert (root / "live-body").read_text().strip() == replacement
    assert marker["pr_body"]["truncated"] is False
    assert len(published) == 2
    assert "complete evidence " * 300 in published[-1]
    wait_for_artifact(root / "reviewer-argv.json")
    argv = json.loads((root / "reviewer-argv.json").read_text())
    prompt = next(arg for arg in argv if "Review PR #7" in arg)
    assert published[-1] in prompt and original in prompt
    assert json.dumps(marker["review_handoff"]) in prompt
    assert list((root / ".claude/worktrees/.harvest-evidence").glob("pr-7-*/fix-manifest.json"))
    wait_for_artifact(worktree / "completion.json")
    run_report_tick(root, env)
    history = json.loads((root / "reports.json").read_text())
    assert history[:2] == published
    assert pipeline.review_reports.digest(marker["dispatch_id"]) in history[-1].splitlines()[1]
    assert pipeline.count_review_rounds([comment(text) for text in history], trusted_author="test-owner") == 2


@pytest.mark.parametrize("kind", ["cap", "escalate"])
@pytest.mark.parametrize("change", [
    "head", "takeover", "hold", "landed", "unchanged", "missing-archive", "legacy-owner",
])
def test_interrupted_fixer_terminal_requires_current_authority(report_repo, original, kind, change):
    root, env = report_repo
    work = prepare_terminal_fixer(root, env, original, kind)
    interrupt_terminal_fixer(root, env)
    intent = work.parent / ".terminal/pr-7.json"
    decision = json.loads(intent.read_text())
    assert decision["kind"] == kind
    assert json.loads((root / "reports.json").read_text()) == [original]
    attempts = work.parent / "7-attempts"
    label = root / "label"
    labels = {"takeover": pipeline.LABEL_REVIEWING, "landed": pipeline.LABEL_NEEDS_HUMAN,
              "hold": pipeline.LABEL_FIXING + "\n" + pipeline.LABEL_NEEDS_HUMAN}
    if change in labels:
        label.write_text(labels[change])
    if change == "hold":
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        write_peer(gh, '''
import os, sys
from pathlib import Path
if sys.argv[1:6] == ["pr", "edit", "7", "--remove-label", "ai:fixing"]:
    label = Path(os.environ["LOOP_TEST_ROOT"]) / "label"
    label.write_text("\\n".join(x for x in label.read_text().splitlines() if x != "ai:fixing"))
    sys.exit(0)
''' + gh.read_text())
    archive = work.parent / ".harvest-evidence" / f"pr-7-{decision['dispatch_id']}"
    if change == "missing-archive":
        archive.rename(root / "preserved-archive")
    if change == "legacy-owner":
        # A previous controller saved the head and dispatch but no authority digest.
        manifest = archive / "fix-manifest.json"
        previous = json.loads(manifest.read_text())
        previous.pop("authority_sha256", None)
        manifest.write_text(json.dumps(previous))
        owner_path(root).rename(root / "owner-backup")
    if change == "head":
        # The saved response and evidence must outlive mutable writer files.
        evidence = {name: (archive / name).read_bytes() for name in (
            "result.json", "fix-manifest.json", "fix-rendered.md",
        )}
        for name in evidence:
            (work / name).write_text("replaced after interruption")
        published = root / "published-head"
        expected = published.read_text() if published.exists() else None
        published.write_text("c" * 40)
    run_report_tick(root, env)
    if change in {"head", "missing-archive", "legacy-owner"}:
        assert json.loads((root / "reports.json").read_text()) == [original]
        assert label.read_text() == pipeline.LABEL_FIXING
        assert json.loads(intent.read_text()) == decision
        assert attempts.read_text() == str(pipeline.MAX_DISPATCH_ATTEMPTS)
        if change == "missing-archive":
            assert not archive.exists()
            (root / "preserved-archive").rename(archive)
        elif change == "legacy-owner":
            (root / "owner-backup").rename(owner_path(root))
        elif expected is None:
            published.unlink()
        else:
            published.write_text(expected)
        run_report_tick(root, env)
    comments = json.loads((root / "reports.json").read_text())
    if change in labels:
        assert comments == [original]
    else:
        assert comments == [original, decision["comment_body"]]
    if change == "head":
        assert {name: (archive / name).read_bytes() for name in evidence} == evidence
    assert label.read_text() == (pipeline.LABEL_REVIEWING if change == "takeover" else pipeline.LABEL_NEEDS_HUMAN)
    assert not intent.exists() and not attempts.exists() and not (work / "dispatch.json").exists()


@pytest.mark.parametrize("kind", ["cap", "escalate"])
@pytest.mark.parametrize("partial", [False, True])
def test_interrupted_fixer_terminal_keeps_pickup_custody(report_repo, original, kind, partial):
    root, env = report_repo
    work = prepare_terminal_fixer(root, env, original, kind)
    # Dispatch persisted the marker, but its in-flight label never landed.
    label = root / "label"
    label.write_text(pipeline.LABEL_CHANGES_REQUESTED)
    interrupt_terminal_fixer(root, env)
    intent = work.parent / ".terminal/pr-7.json"
    decision = json.loads(intent.read_text())
    assert decision["kind"] == kind
    attempts = work.parent / "7-attempts"
    labels = [pipeline.LABEL_CHANGES_REQUESTED]
    label.write_text("\n".join(labels))
    published = root / "published-head"
    expected = published.read_text() if published.exists() else None
    reports = root / "reports.json"
    history = [original]
    for posted in (False, True):
        if partial:
            # This decision escalates. It cannot be the source of a reviewer pickup,
            # either before the post or when retrying the label edit.
            competing = [pipeline.LABEL_REVISED, *labels]
            label.write_text("\n".join(competing))
            run_report_tick(root, env)
            assert label.read_text().splitlines() == competing
            assert json.loads(reports.read_text()) == history
            assert json.loads(intent.read_text()) == decision and (work / "dispatch.json").exists()
            assert attempts.read_text() == str(pipeline.MAX_DISPATCH_ATTEMPTS)
            label.write_text("\n".join(labels))
        # The same head check protects the pending post and the pending
        # relabel after a successful post with a saved receipt.
        published.write_text("c" * 40)
        run_report_tick(root, env)
        assert intent.exists() and json.loads(intent.read_text()) == decision
        assert (work / "dispatch.json").exists()
        assert attempts.read_text() == str(pipeline.MAX_DISPATCH_ATTEMPTS)
        assert label.read_text().splitlines() == labels
        assert json.loads(reports.read_text()) == history
        if expected is None:
            published.unlink()
        else:
            published.write_text(expected)
        if not posted:
            (root / "fail-label").touch()
            run_report_tick(root, env)
            (root / "fail-label").unlink()
            history.append(decision["comment_body"])
            assert json.loads(reports.read_text()) == history

    run_report_tick(root, env)
    assert json.loads(reports.read_text()) == history
    assert (root / "fixer-launches").read_text() == "1"
    assert label.read_text() == pipeline.LABEL_NEEDS_HUMAN
    assert not intent.exists() and not attempts.exists() and not (work / "dispatch.json").exists()
    calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
    edit = next(call for call in calls if "--add-label" in call and pipeline.LABEL_NEEDS_HUMAN in call)
    assert {value for flag, value in zip(edit, edit[1:]) if flag == "--remove-label"} == set(labels)


@pytest.mark.parametrize("fault", ["result", "marker", "both", "damaged"])
def test_pickup_before_fixer_intent_retains_the_original_dispatch(report_repo, original, fault):
    root, env = report_repo
    work = prepare_terminal_fixer(root, env, original, "escalate")
    label = root / "label"
    label.write_text(pipeline.LABEL_CHANGES_REQUESTED)
    owner = owner_path(root)
    receipt = owner.parent / "fix-7.json"
    assert json.loads(receipt.read_text())["status"] == "pending"
    budget = work.parent / "7-attempts"
    before = {p: p.read_bytes() for p in (owner, receipt, budget, label)}
    if fault == "result":
        # No missing-report decision can be made until harvest reads the PR.
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        write_peer(gh, """
import os, sys
if os.environ.get("BLOCK_READ") and "headRefOid,body" in sys.argv:
    sys.exit(1)
""" + gh.read_text())
    missing = "marker" if fault == "damaged" else fault
    artifacts = {"marker": work / "dispatch.json", "result": work / "result.json"}
    removed = {path: path.rename(root / path.name) for key, path in artifacts.items()
               if missing in {"both", key}}
    if fault == "damaged":
        artifacts["marker"].write_text("{")
    run_report_tick(root, dict(env, BLOCK_READ="1"))
    assert not (work.parent / ".terminal/pr-7.json").exists()
    assert (root / "fixer-launches").read_text() == "1"
    assert json.loads((root / "reports.json").read_text()) == [original]
    assert all(p.is_file() and p.read_bytes() == data for p, data in before.items())
    if fault != "result":
        assert "unresolved fixer evidence without a readable dispatch marker" in tick_log_text(root)
    for path, saved in removed.items():
        assert path.exists() == (fault == "damaged")
        saved.replace(path)
    run_report_tick(root, env)
    assert label.read_text() == pipeline.LABEL_NEEDS_HUMAN
    assert (root / "fixer-launches").read_text() == "1"
    assert len(json.loads((root / "reports.json").read_text())) == 2
    assert not budget.exists() and not work.exists()


@pytest.mark.parametrize("fault", [
    "head-read", "missing-result", "unreadable-marker", "non-utf8-marker", "missing-marker", "missing-scratch",
])
def test_pickup_does_not_replace_a_fixer_that_awaits_harvest(report_repo, original, fault):
    root, env = report_repo
    work = prepare_terminal_fixer(root, env, original, "escalate")
    label = root / "label"
    label.write_text(pipeline.LABEL_CHANGES_REQUESTED)
    intent = work.parent / ".terminal/pr-7.json"
    marker = work / "dispatch.json"
    dispatch = marker.read_bytes()
    saved = None
    if fault == "head-read":
        # A failed first harvest has no terminal record yet.
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        write_peer(gh, """
import os, sys
if os.environ.get("BLOCK_READ") and "headRefOid,body" in sys.argv:
    sys.exit(1)
""" + gh.read_text())
    else:
        interrupt_terminal_fixer(root, env)
        saved = json.loads(intent.read_text())
        if fault == "missing-result":
            (work / "result.json").unlink()
            owner_path(root).rename(root / "saved-owner")
        elif fault == "missing-marker":
            marker.unlink()
        elif fault == "missing-scratch":
            work.rename(root / "saved-scratch")
        elif fault == "non-utf8-marker":
            marker.write_bytes(b"\xff")
        else:
            marker.write_text("{")
    run_report_tick(root, dict(env, BLOCK_READ="1"))
    assert (root / "fixer-launches").read_text() == "1"
    assert marker.exists() == (fault not in {"missing-marker", "missing-scratch"})
    if fault == "missing-scratch":
        assert "existing dispatch or pending response retains custody" in tick_log_text(root)
    assert label.read_text() == pipeline.LABEL_CHANGES_REQUESTED
    assert json.loads((root / "reports.json").read_text()) == [original]
    assert (json.loads(intent.read_text()) if intent.exists() else None) == saved
    if fault == "missing-result":
        (root / "saved-owner").rename(owner_path(root))
    elif fault == "missing-scratch":
        (root / "saved-scratch").rename(work)
    elif fault in {"unreadable-marker", "non-utf8-marker", "missing-marker"}:
        marker.write_bytes(dispatch)
    assert marker.read_bytes() == dispatch
    run_report_tick(root, env)
    assert (root / "fixer-launches").read_text() == "1"
    assert label.read_text() == pipeline.LABEL_NEEDS_HUMAN
    comments = json.loads((root / "reports.json").read_text())
    assert len(comments) == 2
    if saved:
        assert comments == [original, saved["comment_body"]]
    assert not intent.exists() and not marker.exists()


@pytest.mark.parametrize("filename", ["result.json", ".pr-body-revision.md"])
def test_fixer_harvest_retries_after_a_nonfile_is_repaired(report_repo, original, filename):
    root, env = report_repo
    prepare_fixer(root, env, original, case="unresolved")
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    marker = work / "dispatch.json"
    dispatch = marker.read_bytes()
    path = work / filename
    saved = root / "original-artifact"
    if path.exists():
        path.rename(saved)
    os.mkfifo(path)
    try:
        run_report_tick(root, env)
        assert path.is_fifo()
        assert marker.read_bytes() == dispatch
        assert (root / "label").read_text() == pipeline.LABEL_FIXING
        assert json.loads((root / "reports.json").read_text()) == [original]
    finally:
        path.unlink(missing_ok=True)
        if saved.exists():
            saved.rename(path)

    run_report_tick(root, env)
    assert (root / "fixer-launches").read_text() == "1"
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    assert len(json.loads((root / "reports.json").read_text())) == 2
    assert not marker.exists()


@pytest.mark.parametrize("damage", [b"{", b"\xff"], ids=["truncated", "non-utf8"])
def test_targeted_fixer_harvest_survives_an_unrelated_damaged_marker(report_repo, original, damage):
    root, env = report_repo
    work = prepare_terminal_fixer(root, env, original, "escalate")
    other = work.parent / "pr-8"
    other.mkdir()
    (other / "dispatch.json").write_bytes(damage)
    (other / "result.json").write_bytes(b"retained fixer evidence")

    run_report_tick(root, env)

    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    assert len(json.loads((root / "reports.json").read_text())) == 2
    assert not work.exists() and (root / "fixer-launches").read_text() == "1"
    assert (other / "dispatch.json").read_bytes() == damage
    assert (other / "result.json").read_bytes() == b"retained fixer evidence"
    assert "corrupt dispatch marker" in tick_log_text(root)


@pytest.mark.parametrize("kind", ["cap", "escalate"])
def test_fresh_fixer_terminal_checks_authority_after_saving_intent(report_repo, original, kind):
    root, env = report_repo
    work = prepare_terminal_fixer(root, env, original, kind)
    interrupt_terminal_fixer(root, env, takeover=True)
    assert (work.parent / ".terminal/pr-7.json").exists()
    assert (root / "label").read_text() == pipeline.LABEL_REVIEWING
    assert json.loads((root / "reports.json").read_text()) == [original]
    run_report_tick(root, env)
    assert not (work.parent / ".terminal/pr-7.json").exists()
    assert (root / "label").read_text() == pipeline.LABEL_REVIEWING
    assert json.loads((root / "reports.json").read_text()) == [original]


@pytest.mark.parametrize("kind,fault", [
    ("escalate", "first-failure"), ("escalate", "head"), ("escalate", "owner"),
    ("escalate", "owner-during-read"), ("escalate", "early-failure"),
    ("escalate", "late-head"), ("cap", "late-close"), ("escalate", "pickup-failure"),
    ("cap", "owner"), ("cap", "marker"), ("cap", "dispatch-id"), ("cap", "receipt"), ("cap", "ref"),
    ("cap", "branch"), ("cap", "unreadable"), ("cap", "takeover"),
    ("refused", "ref"), ("refused", "head"),
])
def test_fixer_terminal_rechecks_before_retry_and_relabel(report_repo, original, kind, fault):
    root, env = report_repo
    work = prepare_terminal_fixer(root, env, original, kind)
    owner = owner_path(root)
    receipt = owner.parent / "fix-7.json"
    marker = work / "dispatch.json"
    dispatch = marker.read_bytes()
    intent = work.parent / ".terminal/pr-7.json"
    attempts = work.parent / "7-attempts"
    if fault == "pickup-failure":
        (root / "label").write_text(pipeline.LABEL_CHANGES_REQUESTED)
        fault = "first-failure"
    initial_label = (root / "label").read_text()
    if fault == "early-failure":
        attempts.write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS - 1))
    original_attempts = attempts.read_text()
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    if fault == "ref":
        env["OTHER"] = competing_commit(root, env)
    write_peer(gh, TERMINAL_POST_FAULT + gh.read_text())
    run_report_tick(root, dict(env, FAULT=fault))
    assert (root / "fault-injected").exists()
    if fault in {"late-head", "late-close"}:
        assert (root / "last-view").exists()
        (root / "pr-state").unlink(missing_ok=True)
    assert intent.exists() and marker.exists()
    assert attempts.read_text() == original_attempts
    expected_label = pipeline.LABEL_REVIEWING if fault == "takeover" else initial_label
    assert (root / "label").read_text() == expected_label
    body = json.loads(intent.read_text())["comment_body"]
    posted = fault not in {"early-failure", "first-failure"}
    assert json.loads((root / "reports.json").read_text()) == ([original, body] if posted else [original])

    # The receipt suppresses only the post. A pending label still needs authority.
    if fault in {"owner", "owner-during-read", "marker", "dispatch-id", "receipt", "ref"}:
        run_report_tick(root, env)
        assert intent.exists() and marker.exists()
        assert (root / "label").read_text() == pipeline.LABEL_FIXING
        assert json.loads((root / "reports.json").read_text()) == [original, body]
    if fault in {"marker", "dispatch-id"}:
        marker.write_bytes(dispatch)
    if fault in {"owner", "owner-during-read", "receipt"}:
        (receipt if fault == "receipt" else owner).write_bytes((root / "original-record").read_bytes())
    if fault == "ref":
        expected = (root / "published-head").read_text() if kind == "cap" else env["LOOP_TEST_SHA"]
        subprocess.run([env["LOOP_TEST_GIT"], "update-ref", "refs/heads/fix", expected],
                       cwd=env["LOOP_TEST_REMOTE"], check=True)
    run_report_tick(root, env)
    assert (root / "label").read_text() == (
        pipeline.LABEL_REVIEWING if fault == "takeover" else pipeline.LABEL_NEEDS_HUMAN
    )
    assert json.loads((root / "reports.json").read_text()) == [original, body]
    assert not intent.exists() and not marker.exists() and not attempts.exists()


# --- Helpers ---


TERMINAL_POST_FAULT = '''
import json, os, subprocess, sys
from pathlib import Path
root = Path(os.environ["LOOP_TEST_ROOT"])
worktrees = root / ".claude/worktrees"
injected = root / "fault-injected"
fault = os.environ.get("FAULT", "")
args = sys.argv[1:]
if (fault and args[:2] == ["pr", "comment"] and not injected.exists()
        and (worktrees / ".terminal/pr-7.json").exists()):
    injected.touch()
    if fault in {"early-failure", "first-failure"}:
        sys.exit(1)
    if fault in {"marker", "dispatch-id"}:
        marker = worktrees / "pr-7/dispatch.json"
        field = "base_ref" if fault == "marker" else "dispatch_id"
        marker.write_text(json.dumps({**json.loads(marker.read_text()), field: "other"}))
    if fault in {"owner", "receipt"}:
        path = worktrees / ".tick-state/publication" / ("pr-7.json" if fault == "owner" else "fix-7.json")
        (root / "original-record").write_bytes(path.read_bytes())
        path.unlink()
    if fault == "ref":
        subprocess.run([os.environ["LOOP_TEST_GIT"], "update-ref", "refs/heads/fix", os.environ["OTHER"]],
                       cwd=os.environ["LOOP_TEST_REMOTE"], check=True)
    if fault == "takeover":
        (root / "label").write_text("ai:reviewing")
if (fault in {"late-head", "late-close"} and injected.exists()
        and args[:2] == ["pr", "view"] and "--json" in args):
    first_view = root / "first-view"
    if first_view.exists():
        (root / "last-view").touch()
        if fault == "late-close":
            (root / "pr-state").write_text("CLOSED")
        else:
            os.environ["LOOP_TEST_SHA"] = "c" * 40
    first_view.touch()
if (fault and injected.exists() and args[:2] == ["pr", "view"] and "--json" in args
        and "headRefOid" in args[args.index("--json") + 1]):
    if fault == "unreadable":
        sys.exit(1)
    if fault == "owner-during-read":
        path = worktrees / ".tick-state/publication/pr-7.json"
        if path.exists():
            (root / "original-record").write_bytes(path.read_bytes())
            path.unlink()
    if fault in {"head", "early-failure", "first-failure"}:
        os.environ["LOOP_TEST_SHA"] = "c" * 40
        os.environ["LOOP_TEST_POST_PUSH_PR"] = json.dumps({"headRefOid": "c" * 40})
    if fault == "branch":
        os.environ["LOOP_TEST_POST_PUSH_PR"] = json.dumps({"headRefName": "other"})
'''


def prepare_terminal_fixer(root, env, original, kind):
    prepare_fixer(root, env, original, case="unresolved" if kind == "escalate" else "mixed")
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    (work.parent / "7-attempts").write_text(str(pipeline.MAX_DISPATCH_ATTEMPTS))
    if kind == "refused":
        hook = Path(env["LOOP_TEST_REMOTE"]) / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
    if kind == "cap":
        # Fail the ordinary re-review post, after publication is confirmed.
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        write_peer(gh, '''
import os, sys
from pathlib import Path
intent = Path(os.environ["LOOP_TEST_ROOT"]) / ".claude/worktrees/.terminal/pr-7.json"
if (sys.argv[1:3] == ["pr", "comment"] and not intent.exists()
        and not (Path(os.environ["LOOP_TEST_ROOT"]) / "fault-injected").exists()):
    sys.exit(1)
''' + gh.read_text())
    return work


def interrupt_terminal_fixer(root, env, *, takeover=False):
    """Interrupt the real controller after saving the intent and before any terminal write."""
    (root.parent / "sitecustomize.py").write_text('''
import os
from pathlib import Path
replace = os.replace
def interrupt(src, dst, *args, **kwargs):
    result = replace(src, dst, *args, **kwargs)
    if Path(dst).parts[-2:] == (".terminal", "pr-7.json"):
        if not os.environ["TAKEOVER"]:
            os._exit(51)
        (Path(os.environ["LOOP_TEST_ROOT"]) / "label").write_text("ai:reviewing")
    return result
os.replace = interrupt
''')
    launcher = Path(__file__).parents[1] / "tick.sh"
    injected = dict(env, PYTHONPATH=str(root.parent), TAKEOVER="yes" if takeover else "")
    result = subprocess.run(["bash", str(launcher), "pr:7"], cwd=root,
                            env=injected, capture_output=True, timeout=40)
    assert result.returncode == (0 if takeover else 51), result.stderr


def fail_receipt_write(root, env):
    """Fail the atomic publication receipt replacement in the harvest process."""
    (root.parent / "sitecustomize.py").write_text('''
import os
from pathlib import Path
replace = os.replace
def fail_prepare(src, dst, *args, **kwargs):
    if Path(dst).name == "fix-7.json":
        Path("fault-injected").touch()
        raise OSError("cannot save prepared receipt")
    return replace(src, dst, *args, **kwargs)
os.replace = fail_prepare
''')
    env["PYTHONPATH"] = str(root.parent)


def fail_git_command(env, command, *, fault=""):
    """Fail one publication check, optionally after a push or a change of custody."""
    env.update(FAIL_COMMAND=command, GIT_FAULT=fault)
    git = Path(env["PATH"].split(os.pathsep)[0]) / "git"
    git.write_text('''#!/bin/sh
if [ "$*" = "$FAIL_COMMAND" ] && {
    [ "$GIT_FAULT" != after-push ] || [ -f "$LOOP_TEST_ROOT/published-head" ]
}; then
    touch "$LOOP_TEST_ROOT/fault-injected"
    if [ "$GIT_FAULT" = takeover ]; then
        printf ai:reviewing > "$LOOP_TEST_ROOT/label"
    fi
    exit 128
fi
''' + git.read_text())


def run_with_archive_fault(root, env, fault):
    """Interrupt a specific copy in the controller, leaving real archive and replay state."""
    (root.parent / "sitecustomize.py").write_text(f'''
import json, shutil, sys
from pathlib import Path
if sys.argv[0].endswith("tick.py"):
    copy = shutil.copyfileobj
    fault = {fault!r}
    def copy_evidence(src, dst, *args, **kwargs):
        source = Path(src.name)
        if source.name == "fix-rendered.md":
            terminal = source.read_text().startswith({pipeline.ESCALATION_MARKER!r})
            if terminal and fault == "missing-manifest":
                source.with_name("fix-manifest.json").unlink()
                Path("fault-injected").touch()
            if fault == "initial" and not Path("fault-injected").exists():
                Path("fault-injected").touch()
                raise OSError("initial rendering unavailable")
        if source.name == "fix-manifest.json" and (
            fault == "persistent" or (fault == "terminal" and json.loads(source.read_text())["outcome"] == "escalate")
        ):
            Path("fault-injected").touch()
            raise OSError("manifest unavailable")
        return copy(src, dst, *args, **kwargs)
    shutil.copyfileobj = copy_evidence
''')
    run_report_tick(root, dict(env, PYTHONPATH=str(root.parent)))
    assert (root / "fault-injected").exists()


# Inject only after confirm_pr has advanced the real owner record to the candidate.
LATE_PUBLICATION_FAULT = '''
import json, os, subprocess, sys
from pathlib import Path
root = Path(os.environ["LOOP_TEST_ROOT"])
owner = root / ".claude/worktrees/.tick-state/publication/pr-7.json"
fault = os.environ.get("FAULT")
args = sys.argv[1:]
if fault == "failed-comment" and args[:2] == ["pr", "comment"] and owner.exists():
    owner.unlink()
    (root / "fault-injected").touch()
    sys.exit(1)
if fault == "failed-label" and args[:2] == ["pr", "edit"] and "--add-label" in args:
    (root / "failed-edit").touch()
    sys.exit(1)
if (fault and args[:2] == ["pr", "view"] and "--json" in args
        and "headRepositoryOwner" in args[args.index("--json") + 1]
        and owner.exists() and json.loads(owner.read_text())["head"] == os.environ["CANDIDATE"]):
    body_guard = "body" in args[args.index("--json") + 1].split(",")
    if fault == "git" and body_guard:
        subprocess.run([os.environ["LOOP_TEST_GIT"], "update-ref", "refs/heads/fix", os.environ["LOOP_TEST_OTHER"]],
                       cwd=os.environ["LOOP_TEST_REMOTE"], check=True)
    elif fault == "revoked" and (root / "live-body").read_text() != os.environ["OLD_BODY"]:
        owner.unlink()
    elif fault == "rolled-back" and len(json.loads((root / "reports.json").read_text())) > 1:
        owner.write_text(json.dumps({**json.loads(owner.read_text()), "head": os.environ["LOOP_TEST_SHA"]}))
    elif fault == "head":
        os.environ["LOOP_TEST_POST_PUSH_PR"] = json.dumps({"headRefOid": "c" * 40})
    elif fault == "repo" and body_guard:
        os.environ["LOOP_TEST_POST_PUSH_PR"] = json.dumps({"headRepositoryOwner": {"login": "other"}})
    elif fault in {"body", "edited"} and body_guard:
        os.environ["LOOP_TEST_POST_PUSH_PR"] = json.dumps({"body": None if fault == "body" else "owner edit"})
    elif fault == "read" or (fault == "failed-label" and (root / "failed-edit").exists()):
        os.environ["LOOP_TEST_INVALID_CONFIRMATION"] = "1"
    else:
        fault = None
    if fault:
        (root / "fault-injected").touch()
'''


def interrupt_fixer_push(root, env):
    # Terminate only this test's controller after receive-pack but before it
    # sees the result. A second push would kill the retry too.
    (root / "interrupt-push").touch()
    launcher = Path(__file__).parents[1] / "tick.sh"
    killed = subprocess.run(["bash", str(launcher), "pr:7"], cwd=root, env=env,
                            capture_output=True, timeout=40)
    assert killed.returncode != 0


def publish_stale_fix(root, env, original, report):
    prepare_fixer(root, env, original)
    (root / "live-body").write_text(STALE_PR_BODY)
    run_report_tick(root, env)
    work = root / ".claude/worktrees/pr-7"
    wait_for_engine_result(work)
    source = (work / "result.json").read_bytes()
    result = json.loads(source)["structured_output"]
    candidate = result["published_head"]
    (work / ".pr-body-revision.md").write_text(fixer_revision_file(
        REVISED_PR_BODY, dispatch_id=result["dispatch_id"], head=candidate))
    install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
    run_report_tick(root, dict(env, LOOP_TEST_POST_PUSH_PR=json.dumps({"headRefOid": env["LOOP_TEST_SHA"]})))
    owner = owner_path(root)
    receipt = owner.parent / "fix-7.json"
    assert (work / "result.json").read_bytes() == source
    assert "stale_since" in json.loads(receipt.read_text())
    assert json.loads(owner.read_text())["head"] == env["LOOP_TEST_SHA"]
    return work, owner, receipt, candidate


def competing_commit(root, env):
    git = env["LOOP_TEST_GIT"]
    tree = subprocess.check_output([git, "rev-parse", "HEAD^{tree}"], cwd=root, text=True).strip()
    return subprocess.check_output([git, "-c", "user.name=Other", "-c", "user.email=o@example.invalid",
                                    "commit-tree", tree, "-m", "competitor"],
                                   cwd=env["LOOP_TEST_REMOTE"], text=True).strip()


def review_at(report, base, head, ref=""):
    return pipeline.harvest_review(
        review=json.dumps(report), comments="[]", pinned_base=base, current_base=base,
        pinned_head=head, current_head=head, pinned_base_ref=ref, current_base_ref=ref,
        trusted_author="test-owner", report_protocol_version=2, review_identity="origin",
    )["comment_body"]


def revision_for(snapshot, **values):
    return {
        "report_protocol_version": 2, "dispatch_id": "fix-run", "pinned_head": "a" * 40,
        "published_head": "b" * 40, "review_sha256": snapshot["comment_sha256"],
        "outcome": "FIXES_PUSHED_RECHECK_NEEDED",
        "revision_summary": "Retain evidence after failure.\n\nOnly publication ownership changed.",
        "findings": [dict(reference=ref, disposition=decision, assessment="Confirmed against the owner contract.",
                          evidence="```sh\npytest -k retry\n```\n\nPassed the retained-source probe.",
                          change="The publication owner retains the result until acknowledgement.\n\nThe replacement trades disk space for recoverability.")
                     for ref, decision in zip(snapshot["finding_refs"], ["repair", "replacement", "no-change"])],
        "verification": "Executed the failed-post probe and affected tests: passed. CI not run locally.",
        "verification_status": "passed", "verification_waiver": "",
        "documentation": "Updated the operator recovery instructions.",
        "remaining_work": "Independent review remains required.",
        "additional_context": "### Tradeoffs\n\n" + "complete evidence " * 300,
        **values,
    }


def harvest_revision(original, revision, *, raw=None, engine_exit=0, structured=None,
                     omit_structured=False, **values):
    event = {"type": "result", "is_error": False, "claude_exit_status": engine_exit,
             "report_protocol_version": 2, "result": json.dumps(revision) if raw is None else raw}
    if structured is not None and not omit_structured:
        event["structured_output"] = structured
    return pipeline.harvest_fix(
        result=json.dumps(event),
        dispatch_id=values.pop("dispatch_id", "fix-run"), review_sha256=pipeline.review_reports.digest(original),
        report_protocol_version=2, review_handoff=pipeline.review_reports.handoff(original),
        **{"pinned_head": "a" * 40, "current_head": "b" * 40, **values},
    )


def owner_path(root):
    return root / ".claude/worktrees/.tick-state/publication/pr-7.json"


def adopt_pr(root, env):
    launcher = Path(__file__).parents[1] / "pr-pipeline.sh"
    return subprocess.run(["bash", str(launcher), "adopt", "pr:7"], cwd=root,
                          env={**env, "PR_PIPELINE_HOME": str(launcher.parents[2])},
                          capture_output=True, text=True, timeout=40)


def path_response(path_review):
    snapshot = pipeline.review_reports.handoff(path_review)
    response = revision_for(snapshot, report_protocol_version=4, test_evidence="Added retry probes.")
    for key in ("documentation", "revision_summary", "remaining_work", "additional_context"):
        del response[key]
    first, second = response["findings"]
    first.update(path_answers=[
        dict(reference=first["reference"] + ":P1", kind="test", evidence="test_retry retains work."),
        dict(reference=first["reference"] + ":P2", kind="no-change", evidence="Ack permits removal."),
        dict(reference=first["reference"] + ":P3", kind="test", evidence="test_crash resumes."),
    ], added_paths=[dict(path="offline retry", kind="test", evidence="test_offline replays once.")])
    second.update(path_answers=[
        dict(reference=second["reference"] + ":P1", kind="test", evidence="test_lost_ack deduplicates."),
    ], added_paths=[])
    return response


def install_codex_fixer(env):
    # Reuse the same authored report via the Codex final-message adapter.
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    writer = (bin_dir / "claude").read_text()
    writer = writer.replace("prompt = sys.stdin.read()", """if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.171.0")
    sys.exit(0)
prompt = sys.stdin.read()""")
    (bin_dir / "codex").write_text(writer.replace("print(json.dumps(event))", """
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": raw}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 5}}))"""))


def prepare_fixer(root, env, original, *, engine="claude", case="mixed", managed=True, template=None):
    (root / "reports.json").write_text(json.dumps([original]))
    (root / "label").write_text(pipeline.LABEL_CHANGES_REQUESTED)
    env["LOOP_TEST_STAGE"] = "fix"
    env["FIX_REPORT_CASE"] = case
    if engine == "claude-ds":
        env["DEEPSEEK_API_KEY"] = "offline-fixture"
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write(f'fix_engine="{engine}"\n')
    publication_remote(root, env, fix=True)
    if not managed:
        owner_path(root).unlink()
    claude = Path(env["PATH"].split(os.pathsep)[0]) / "claude"
    if template is None:
        template = revision_for(pipeline.review_reports.handoff(original))
    claude.write_text(f"#!{sys.executable}\n" + f'''import json, os, subprocess, sys
from pathlib import Path
root = Path(os.environ["LOOP_TEST_ROOT"])
prompt = sys.stdin.read()
schema_bound = "--json-schema" in sys.argv
(root / "fixer-argv.json").write_text(json.dumps(sys.argv[1:]))
(root / "fixer-launches").write_text(str(int((root / "fixer-launches").read_text()) + 1) if (root / "fixer-launches").exists() else "1")
marker = json.loads(Path("dispatch.json").read_text())
report = {template!r}
report.update(dispatch_id=marker["dispatch_id"], pinned_head=marker["head_sha"])
git = os.environ["LOOP_TEST_GIT"]
case = os.environ["FIX_REPORT_CASE"]
head = marker["head_sha"]
if case == "repeat":
    report["review_sha256"] = marker["review_sha256"]
    for finding, ref in zip(report["findings"], marker["review_handoff"]["finding_refs"], strict=True):
        for answer in finding["path_answers"]:
            answer["reference"] = ref + ":" + answer["reference"].rsplit(":", 1)[1]
        finding["reference"] = ref
if case not in ("no-change", "unresolved"):
    Path("feature").write_text("verified" + ((root / "fixer-launches").read_text() if case == "repeat" else ""))
    subprocess.run([git, "add", "feature"], check=True)
    subprocess.run([git, "commit", "-m", "fix: fixture repair\\n\\nWhat:\\nRepair\\n\\nWhy:\\nEvidence"], check=True, capture_output=True)
    head = subprocess.check_output([git, "rev-parse", "HEAD"], text=True).strip()
report["published_head"] = head
if case == "no-change":
    report["outcome"] = "NO_CHANGES_RECHECK_NEEDED"
    for finding in report["findings"]:
        finding["disposition"] = "no-change"
    report["additional_context"] += "\\n```text\\nNEEDS_HUMAN_DECISION\\nFIXES_PUSHED_RECHECK_NEEDED\\n```"
elif case == "unresolved":
    report["outcome"] = "NEEDS_HUMAN_DECISION"
    report["findings"][0]["disposition"] = "unresolved"
elif case == "missing":
    report["findings"].pop()
elif case == "duplicate":
    report["findings"].append(report["findings"][0])
elif case == "head-mismatch":
    report["published_head"] = "c" * 40
elif case == "oversize":
    report["additional_context"] = "界" * 21000
raw = "FIXES_PUSHED_RECHECK_NEEDED" if case == "bare" else json.dumps(report)
event = {{"type": "result", "subtype": "success", "is_error": False, "result": raw,
         "usage": {{"output_tokens": 19}}}}
if schema_bound and case not in ("bare", "structured-missing"):
    # The shape a live `claude -p --output-format stream-json --json-schema`
    # run emits: prose text, a StructuredOutput tool call, then a result
    # event carrying the validated object in structured_output.
    prose = "The PR body replacement is written, which is the last step before the report."
    print(json.dumps({{"type": "assistant", "message": {{"content": [
        {{"type": "text", "text": prose}},
        {{"type": "tool_use", "id": "toolu_report", "name": "StructuredOutput", "input": report}}]}}}}))
    event["structured_output"] = report
    if case == "prose":
        event["result"] = prose + "\\n" + raw
if case == "quota":
    event.update(is_error=True, api_error_status=429, result="quota exceeded")
print(json.dumps(event))
if case == "padded-type":
    print(json.dumps({{"type": "result ", "is_error": True, "result": "NEEDS_HUMAN_DECISION"}}))
''')
