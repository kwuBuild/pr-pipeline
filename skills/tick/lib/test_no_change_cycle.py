"""No-push fixer/reviewer cycles through the real harvest effect paths."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from conftest import comment_pages, fixer_result, writer_fields, writer_harvest_decision

import pipeline
import tick


@pytest.mark.parametrize("lose_receipt, max_iterations", [
    (False, None), (True, None),
    # A configured round limit moves the cap the real harvest applies.
    (False, 2),
])
def test_unchanged_head_cycle_caps_and_replayed_harvest_counts_once(
    tmp_path: Path, lose_receipt: bool, max_iterations: int | None, published_fix, clean_review_merge,
) -> None:
    wt_root = tmp_path / "worktrees"
    wt_dir = wt_root / "pr-42"
    wt_dir.mkdir(parents=True)
    comments: list[dict[str, str]] = []
    transitions: list[str] = []
    allow_relabel = False

    def read(*args: str) -> object:
        if args[:2] == ("api", "graphql"):
            return comment_pages(comments)
        return {"headRefOid": "a" * 40, "baseRefName": "main", "body": "",
                "number": 42, "state": "OPEN", "isCrossRepository": False,
                "labels": [{"name": "ai:reviewing"}]}

    def post(*args: str) -> subprocess.CompletedProcess[str]:
        assert args[:3] == ("pr", "comment", "42")
        comments.append({"lastEditedAt": None, "editor": None, "includesCreatedEdit": False, "author": {"login": "test-owner"}, "body": Path(args[args.index("--body-file") + 1]).read_text()})
        return subprocess.CompletedProcess(args, 0, stdout="https://example.test/comment")

    def converge(_entity: str, _number: int, label: str, **_kwargs: object) -> bool:
        transitions.append(label)
        return allow_relabel

    decision = {"pr_number": 42, "action": "harvest", "kill": False}
    fix_round = ""
    cap = pipeline.MAX_ITERATIONS if max_iterations is None else max_iterations
    tuning = {} if max_iterations is None else {"max_iterations": max_iterations}
    with (
        mock.patch("tick.gh_json", side_effect=read),
        mock.patch("tick.gh", side_effect=post),
        mock.patch("tick.git", return_value="b" * 40),
        mock.patch("tick._converge_pipeline_labels", side_effect=converge),
        mock.patch("tick.cleanup_scratch"),
    ):
        for round_index in range(cap):
            wt_dir.mkdir(exist_ok=True)
            write_marker(wt_dir, stage="review", dispatch=f"review-{round_index}", fix_round=fix_round)
            (wt_dir / "review.json").write_text(json.dumps({
                "verdict": "changes_requested", "findings": [
                    {"severity": "major", "file": "guard.py", "summary": "Guard missing"},
                ],
            }))
            allow_relabel = False
            tick._harvest_one_reviewer(decision, str(wt_root), None, None, **tuning)
            assert pipeline.count_review_rounds(comments, trusted_author="test-owner") == round_index + 1
            allow_relabel = True
            tick._harvest_one_reviewer(decision, str(wt_root), None, None, **tuning)
            assert pipeline.count_review_rounds(comments, trusted_author="test-owner") == round_index + 1
            if round_index == cap - 1:
                assert transitions[-1] == pipeline.LABEL_MAX_ITERATIONS
                break
            assert transitions[-1] == pipeline.LABEL_CHANGES_REQUESTED

            original_review = comments[-1]["body"]
            handoff = pipeline.review_reports.handoff(original_review)
            write_marker(wt_dir, stage="fix", dispatch=f"fix-{round_index}", handoff=handoff)
            (wt_dir / "result.json").write_text(fixer_result(
                dispatch_id=f"fix-{round_index}", pinned="a" * 40, candidate="a" * 40, handoff=handoff,
            ))
            allow_relabel = False
            fix_decision = writer_harvest_decision(wt_dir)
            tick._harvest_one_fixer(fix_decision, str(wt_root), None, None)
            assert transitions[-1] == pipeline.LABEL_REVISED
            published = comments[-1]["body"]
            if lose_receipt:
                Path(tick._comment_receipt_path(
                    str(wt_root), "pr", 42, tick._FIX_COMMENT_KIND,
                )).unlink()
            count_before = len(comments)
            allow_relabel = True
            tick._harvest_one_fixer(fix_decision, str(wt_root), None, None)
            assert transitions[-1] == pipeline.LABEL_REVISED
            assert len(comments) == count_before + int(lose_receipt)
            assert comments[-1]["body"] == published
            next_round, reasoning = pipeline.latest_fixer_context(comments, trusted_author="test-owner")
            assert pipeline.fixer_original_review(comments, reasoning, trusted_author="test-owner") == original_review
            assert next_round and next_round != fix_round
            assert "current caller already guards" in reasoning
            fix_round = next_round
        published_fix.unchanged.assert_called()
        published_fix.publish.assert_not_called()
        assert pipeline.LABEL_READY_FOR_HUMAN not in transitions


def test_harvest_cli_threads_no_change_identity(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    result_path = tmp_path / "result.json"
    handoff = pipeline.review_reports.comment_handoff("Fix this")
    snapshot = tmp_path / "handoff.json"
    snapshot.write_text(json.dumps(handoff))
    result_path.write_text(fixer_result(dispatch_id="fix-42", pinned="a" * 40, candidate="a" * 40))
    assert pipeline.main([
        "harvest-fix", "--result", str(result_path), "--pinned-head", "a" * 40,
        "--current-head", "a" * 40, "--dispatch-id", "fix-42",
        "--review-sha256", handoff["comment_sha256"], "--report-protocol-version", "2",
        "--review-handoff", str(snapshot),
    ]) == 0
    fix = json.loads(capsys.readouterr().out)
    assert fix["candidate"] == "a" * 40 and not fix["label"] and not fix["post_comment"]
    assert f"<!-- pr-pipeline:fix-review {handoff['comment_sha256']} -->" in fix["rendered_report"]
    fix_round, _ = pipeline.latest_fixer_context([{"lastEditedAt": None, "editor": None, "includesCreatedEdit": False, "author": {"login": "test-owner"}, "body": fix["rendered_report"]}], trusted_author="test-owner")
    comments_path = tmp_path / "comments.json"
    comments_path.write_text("[]")
    review_path = tmp_path / "review.json"
    review_path.write_text(json.dumps({"verdict": "ready_for_human", "findings": []}))
    args = [
        "harvest-review", "--trusted-author", "test-owner", "--review", str(review_path), "--comments", str(comments_path),
        "--pinned-base", "b", "--current-base", "b", "--pinned-head", "a",
        "--current-head", "a", "--fix-round", fix_round,
    ]
    assert pipeline.main(args) == 0
    review = json.loads(capsys.readouterr().out)
    assert review["label"] == pipeline.LABEL_READY_FOR_HUMAN
    assert fix_round in review["comment_body"]
    comments_path.write_text(json.dumps([{"lastEditedAt": None, "editor": None, "includesCreatedEdit": False, "author": {"login": "test-owner"}, "body": review["comment_body"]}]))
    assert pipeline.main(args) == 0
    assert json.loads(capsys.readouterr().out)["post_comment"] is False


# --- Helpers ---


def write_marker(
    wt_dir: Path, *, stage: str, dispatch: str, fix_round: str = "", handoff: dict | None = None,
) -> None:
    marker = {
        "engine": "codex" if stage == "review" else "claude", "stage": stage,
        "pr_number": 42, "deadline": 9999999999, "base_ref": "main",
        "base_sha": "b" * 40, "head_sha": "a" * 40,
        "pre_label": pipeline.LABEL_REVISED if stage == "review" else pipeline.LABEL_CHANGES_REQUESTED,
        "dispatch_id": dispatch, "pid": 12345, "pgid": 12345, "start_time": 9999999000,
    }
    if fix_round:
        marker["fix_round"] = fix_round
    if handoff:
        marker.update(writer_fields(stage))
        marker.update(review_handoff=handoff, review_sha256=handoff["comment_sha256"])
    (wt_dir / "dispatch.json").write_text(json.dumps(marker))
