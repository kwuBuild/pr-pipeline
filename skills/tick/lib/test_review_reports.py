"""Expressive report protocol, publication, and immutable finding handoff."""

from __future__ import annotations

import copy
import inspect
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pipeline
import pytest

from test_smoke_loop import GH_SHIM, loop_repo, write_peer  # noqa: F401


@pytest.fixture
def report():
    return {
        "report_protocol_version": 2,
        "verdict": "changes_requested",
        "reasoning": "A failed publication deletes the only evidence.",
        "scope": "Inspected archive ownership and executed the failed-post path.",
        "findings": [{
            "id": "F1", "severity": "major", "location": "worker.py:42",
            "explanation": "When posting fails, cleanup deletes the result.\n\nThe next tick cannot retry.",
            "evidence": "Reproduced with:\n\n```sh\npytest -k failed_post\n```\n\nExpected retained result; got missing file.",
            "resolution": "",
        }],
        "verification": "Executed the failed-post test: failed as described. CI unavailable (no credentials).",
        "risks": "Other delivery failures were not executed; owner should verify those before release.",
        "observations": "### Outside agreed scope\n\nA queue metric could help operators.",
    }


@pytest.fixture
def path_report(report):
    finding = dict(report["findings"][0], rule="Retain unpublished work.", owner="worker.finish",
                   discovery="Callers of finish and both post outcomes.", single_path_reason="",
                   paths=[
                       dict(id="P1", path="retry after rejection", status="fails", evidence="Result removed."),
                       dict(id="P2", path="accepted post", status="holds", evidence="Cleanup follows ack."),
                       dict(id="P3", path="interrupted post", status="not checked", evidence="No fault injector."),
                   ])
    other = dict(finding, id="F2", severity="blocker", rule="Never send twice.", owner="worker.send",
                 discovery="All sends.", single_path_reason="Only the retry loop re-enters send.",
                 paths=[dict(id="P1", path="lost ack", status="fails", evidence="Two sends.")])
    return dict(report, report_protocol_version=4, findings=[finding, other])


@pytest.fixture
def report_repo(loop_repo):
    root, env = loop_repo
    env["PR_PIPELINE_PYTHON"] = sys.executable
    env["LOOP_TEST_STAGE"] = "review"
    (root / "label").write_text("ai:reviewing")
    (root / "reports.json").write_text("[]")
    gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    write_peer(gh, REPORT_GH_SHIM + GH_SHIM)
    engine = gh.with_name("claude")
    engine.write_text(f"#!{sys.executable}\n" + '''import json, sys
from pathlib import Path
Path("consumed-prompt.txt").write_text(sys.stdin.read())
print(json.dumps({"result": "Offline fixer fixture\\nNEEDS_HUMAN_DECISION"}))
''')
    yield root, env


@pytest.mark.parametrize("damage", [
    pytest.param("lookup", marks=pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")),
    "bad-encoding",
])
def test_review_does_not_spend_a_slot_when_another_worker_is_unreadable(report_repo, report, damage):
    from test_smoke_loop import tick_log_text

    root, env = report_repo
    (root / "label").write_text("ai:implemented")
    install_reviewer_shim(root, env, report)
    other = root / ".claude/worktrees/pr-8"
    other.mkdir(parents=True)
    marker = other / "dispatch.json"
    payload = b"{}" if damage == "lookup" else b"\xff"
    marker.write_bytes(payload)
    mode = other.stat().st_mode
    try:
        if damage == "lookup":
            other.chmod(0)
            with pytest.raises(PermissionError):
                marker.stat()
        result = run_report_tick(root, env)
    finally:
        other.chmod(mode)

    assert marker.read_bytes() == payload
    assert (root / "label").read_text() == "ai:implemented"
    assert not (other.parent / "pr-7/dispatch.json").exists()
    assert not (root / "reviewer-argv.json").exists()
    assert "admission_error" in tick_log_text(root)
    assert "in_flight=unknown" in result.stdout + result.stderr
    assert "stall scan failed" not in result.stderr


@pytest.mark.parametrize("damage", [
    "rule", "owner", "discovery", "single_path_reason", "empty", "duplicate", "bad-id",
    "status", "evidence", "path", "multiline", "downgrade",
])
def test_review_requires_an_unambiguous_path_list(path_report, damage):
    assert pipeline.validate_review(path_report, report_protocol_version=4) == "changes_requested"
    finding, other = path_report["findings"]
    paths = finding["paths"]
    if damage in ("rule", "owner", "discovery"):
        finding[damage] = " "
    elif damage == "single_path_reason":
        other[damage] = ""
    elif damage == "empty":
        other["paths"] = []
    elif damage == "duplicate":
        paths.append(paths[0])
    elif damage == "bad-id":
        paths[0]["id"] = "F2:P1"
    elif damage == "multiline":
        paths[0]["evidence"] = "yes\nno"
    elif damage == "downgrade":
        path_report["report_protocol_version"] = 2
    else:
        paths[0][damage] = "unknown" if damage == "status" else " "
    assert pipeline.validate_review(path_report, report_protocol_version=4) is None


def test_path_metadata_preserves_local_ids_and_rejects_damaged_lists(path_report):
    path_report["findings"][0]["paths"][0]["evidence"] = "<!-- pr-pipeline:review -->"
    body = harvest(path_report, version=4)["comment_body"]
    assert body.count(pipeline.REVIEW_MARKER) == 1
    assert "&lt;!-- pr-pipeline:review -->" in body
    snapshot = pipeline.review_reports.handoff(body)
    assert snapshot["version"] == 4
    assert snapshot["path_ids"] == {"F1": ["P1", "P2", "P3"], "F2": ["P1"]}
    for finding in path_report["findings"]:
        for key in ("rule", "owner", "discovery", "single_path_reason"):
            assert finding[key] in body
        for path in finding["paths"]:
            assert any(all(path[k] in line for k in ("path", "status", "id")) for line in body.splitlines())
    for bad in (None, {}, {"F1": ["P1"]}, {"F1": ["P1"], "F2": ["P2", "P2"]},
                {"F1": ["P1"], "F2": [{}]}, {"F1": ["P1"], "F2": ["P:1"]}):
        assert not pipeline.review_reports.valid_handoff(dict(snapshot, path_ids=bad))
    with pytest.raises(ValueError):
        pipeline.review_reports.handoff(body.replace('"P2"', '"P1"'))


def test_new_report_is_valid_and_retains_free_form_evidence(report):
    assert pipeline.validate_review(report, report_protocol_version=2) == "changes_requested"
    result = harvest(report)
    assert result["label"] == pipeline.LABEL_CHANGES_REQUESTED
    assert result["post_comment"] is True
    for field in ("reasoning", "scope", "verification", "risks", "observations"):
        assert report[field] in result["comment_body"]
    for field in ("explanation", "evidence"):
        assert report["findings"][0][field] in result["comment_body"]


def test_verdict_leads_directly_to_findings_and_their_reproductions(report):
    finding = report["findings"][0]
    finding["resolution"] = "Keep the result until publication succeeds."
    body = harvest(report)["comment_body"]
    handoff = pipeline.review_reports.handoff(body)
    [reference] = handoff["finding_refs"]
    assert reference == handoff["identity"] + ":F1"
    visible = body.split("\n\n", 1)[1]
    assert visible.startswith("**Outcome:** `changes_requested`\n\n## Findings\n")
    parts = [reference, finding["explanation"], finding["evidence"], finding["resolution"],
             report["reasoning"], report["scope"], report["verification"], "**Codex review**"]
    positions = [visible.index(part) for part in parts]
    assert positions == sorted(positions)


def test_clean_report_needs_no_invented_finding_or_optional_sections(report):
    report.update(verdict="ready_for_human", findings=[], reasoning="The ownership change preserves retries.",
                  scope="Recovery after failed publication.", risks="", observations="",
                  verification="After a rejected post, the next tick retried the [saved result](worker.py#L42).")
    result = harvest(report)
    assert result["label"] == pipeline.LABEL_READY_FOR_HUMAN
    body = result["comment_body"]
    assert body.split("\n\n", 1)[1].startswith("**Outcome:** `ready_for_human`")
    for field in ("reasoning", "scope", "verification"):
        assert report[field] in body
    for section in ("## Findings", "## Remaining risks", "## Additional observations"):
        assert section not in body


def test_retained_v2_report_can_omit_observations_and_resolution(report):
    del report["observations"], report["findings"][0]["resolution"]
    result = harvest(report)
    assert result["label"] == pipeline.LABEL_CHANGES_REQUESTED
    body = result["comment_body"]
    assert report["risks"] in body and report["findings"][0]["evidence"] in body
    assert "Additional observations" not in body and "Suggested resolution" not in body


def test_blank_optional_text_leaves_no_empty_sections(report):
    report.update(risks=" ", observations="\n")
    report["findings"][0].update(location=" ", resolution="\n")
    body = harvest(report)["comment_body"]
    assert report["findings"][0]["evidence"] in body
    for label in ("**Location:**", "**Suggested resolution**", "## Remaining risks", "## Additional observations"):
        assert label not in body


@pytest.mark.parametrize("defect", ["legacy", "missing", "missing-id", "invalid-risks", "duplicate",
                                    "unknown", "contradiction", "wrong-version"])
def test_invalid_new_report_cannot_downgrade_or_dispatch_a_fixer(report, defect):
    if defect == "legacy":
        report = {"verdict": "ready_for_human", "findings": []}
    elif defect == "missing":
        del report["verification"]
    elif defect == "missing-id":
        del report["findings"][0]["id"]
    elif defect == "invalid-risks":
        report["risks"] = None
    elif defect == "duplicate":
        report["findings"].append(copy.deepcopy(report["findings"][0]))
    elif defect == "unknown":
        report["verdict"] = "maybe"
    elif defect == "wrong-version":
        report["report_protocol_version"] = True
    else:
        report["verdict"] = "ready_for_human"
    result = harvest(report)
    assert result["label"] == pipeline.LABEL_NEEDS_HUMAN
    assert result["rounds"] == 0
    assert result["validation_reason"]
    assert not result["comment_body"].startswith(pipeline.REVIEW_MARKER)


def test_human_decision_is_valid_and_is_not_a_completed_round(report):
    report.update(verdict="needs_human_decision", findings=[], reasoning="Recovery remains unproved.",
                  scope="Recovery after failed publication.",
                  verification="The staging queue is inaccessible, so replay after interruption is unverified.")
    assert pipeline.validate_review(report, report_protocol_version=2) == "needs_human_decision"
    result = harvest(report)
    assert result["label"] == pipeline.LABEL_NEEDS_HUMAN
    body = result["comment_body"]
    assert body.startswith(pipeline.ESCALATION_MARKER)
    assert body.split("\n\n", 1)[1].startswith("**Outcome:** `needs_human_decision`")
    assert "## Findings" not in body
    assert body.count(report["verification"]) == 1
    assert pipeline.count_review_rounds([comment(body)], trusted_author="test-owner") == 0


@pytest.mark.parametrize("text", ["x" * 60001, "界" * 20001], ids=["characters", "utf8"])
def test_oversized_comment_is_retained_as_evidence_not_truncated(report, text):
    report["observations"] = text
    result = harvest(report)
    assert result["label"] == pipeline.LABEL_NEEDS_HUMAN
    assert text in result["rendered_report"]
    assert "60,000" in result["validation_reason"]
    assert text not in result["comment_body"]


def test_markers_in_authored_code_are_neutralized_without_losing_fences(report):
    report["observations"] = "```md\n<!-- pr-pipeline:review -->\nNEEDS_HUMAN_DECISION\n```"
    result = harvest(report)
    body = result["comment_body"]
    assert "```md\n&lt;!-- pr-pipeline:review -->\nNEEDS_HUMAN_DECISION\n```" in body
    assert pipeline.count_review_rounds([comment(body)], trusted_author="test-owner") == 1
    replay = harvest(report, comments=[comment(body)])
    assert replay["post_comment"] is False
    assert replay["rounds"] == 1


@pytest.mark.parametrize("case", ["clean", "detailed", "legacy", "invalid", "duplicate", "human", "oversized"])
def test_wrapper_to_real_tick_preserves_reports_and_fixer_handoff(report_repo, report, case):
    root, env = report_repo
    protocol = None if case == "legacy" else 2
    if case in {"clean", "legacy"}:
        report.update(verdict="ready_for_human", findings=[])
    if case in {"invalid", "legacy"}:
        report = {"verdict": "ready_for_human", "findings": []}
    if case == "duplicate":
        report["findings"].append(copy.deepcopy(report["findings"][0]))
    if case == "human":
        report.update(verdict="needs_human_decision", findings=[])
    if case == "oversized":
        report["observations"] = "界" * 21000
    worktree = seed_wrapper(root, env, report, protocol)
    run_report_tick(root, env)
    published = json.loads((root / "reports.json").read_text())
    if not published and protocol == 2:
        # On the unchanged baseline, unknown protocol fields must retain the
        # complete dispatch and result. The publication assertion below then
        # fails for the intended missing capability, not destructive cleanup.
        assert json.loads((worktree / "review.json").read_text()) == report
        assert json.loads((worktree / "dispatch.json").read_text())["report_protocol_version"] == 2
        assert (root / "label").read_text() == pipeline.LABEL_REVIEWING
    assert len(published) == 1
    body = published[0]
    if case == "legacy":
        assert "Legacy report" in body
    elif case in {"clean", "detailed", "human"}:
        assert report["verification"] in body
        assert report["observations"] in body
    else:
        archives = list((root / ".claude/worktrees/.harvest-evidence").glob("pr-7-*/review.json"))
        assert len(archives) == 1
        assert json.loads(archives[0].read_text()) == report
        manifest = json.loads(archives[0].with_name("review-manifest.json").read_text())
        assert manifest["validation_reason"]
    if case == "detailed":
        assert report["findings"][0]["evidence"] in body
        prompt = (worktree / "prompt.txt").read_text()
        assert body in prompt
        marker = json.loads((worktree / "dispatch.json").read_text())
        assert marker["review_handoff"]["finding_refs"][0].endswith(":F1")
        assert marker["review_handoff"]["comment_sha256"] == pipeline.review_reports.digest(body)
    elif case in {"human", "invalid", "duplicate", "oversized"}:
        assert body.startswith(pipeline.ESCALATION_MARKER)
        assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
        assert pipeline.count_review_rounds([comment(body)], trusted_author="test-owner") == 0
    else:
        assert (root / "label").read_text() == pipeline.LABEL_READY_FOR_HUMAN
    assert not list((root / ".claude/worktrees").glob("pr-*/.tmp-result-*"))


@pytest.mark.parametrize("fault", ["comment", "label", "archive", "manifest"])
def test_invalid_report_retains_source_and_custody_until_publication_succeeds(report_repo, fault):
    root, env = report_repo
    invalid = {"verdict": "ready_for_human", "findings": []}
    worktree = seed_wrapper(root, env, invalid, 2)
    if fault == "archive":
        obstacle = root / ".claude/worktrees/.harvest-evidence"
        obstacle.write_text("not a directory")
    elif fault == "manifest":
        obstacle = worktree / "review-manifest.json"
        obstacle.mkdir()
    else:
        obstacle = root / f"fail-{fault}"
        obstacle.touch()
    run_report_tick(root, env)
    assert (worktree / "dispatch.json").exists()
    assert json.loads((worktree / "review.json").read_text()) == invalid
    assert (root / "label").read_text() == pipeline.LABEL_REVIEWING
    if obstacle.is_dir():
        obstacle.rmdir()
    else:
        obstacle.unlink()
    run_report_tick(root, env)
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    assert not worktree.exists()
    assert len(json.loads((root / "reports.json").read_text())) == 1


def test_new_report_held_outcome_uses_dispatch_version(report):
    assert pipeline.held_completion_outcome("review", report, report_protocol_version=2) == "changes_requested"
    assert pipeline.held_completion_outcome("review", report) == pipeline.OUTCOME_UNRECOGNIZED


def test_human_decision_remains_expressible_under_a_later_human_hold():
    body = pipeline.render_held_completion_comment(
        stage="review", outcome="needs_human_decision",
    )
    assert "needs_human_decision" in body


def test_handoff_assigns_stable_legacy_ids_and_rejects_ambiguous_text():
    body = pipeline.render_review_comment(
        verdict="changes_requested", findings=[{"severity": "major", "file": "worker.py:42", "summary": "Retain evidence."}],
        base_sha="b" * 40, head_sha="a" * 40,
    )
    first = pipeline.review_reports.handoff(body)
    assert first == pipeline.review_reports.handoff(body)
    assert first["finding_refs"] == [first["identity"] + ":F1"]
    second = pipeline.review_reports.handoff(body.replace("Retain evidence.", "Keep source."))
    assert first["finding_refs"] != second["finding_refs"]
    with pytest.raises(ValueError, match="ambiguous"):
        pipeline.review_reports.handoff(body + "\n- unexplained extra prose")


def test_real_fixer_dispatch_holds_ambiguous_authenticated_legacy_report(report_repo):
    root, env = report_repo
    body = pipeline.render_review_comment(
        verdict="changes_requested", base_sha=env["LOOP_TEST_SHA"], head_sha=env["LOOP_TEST_SHA"],
        findings=[{"severity": "major", "file": "worker.py:42", "summary": "Retain evidence."}],
    ) + "\n- unexplained extra prose"
    (root / "reports.json").write_text(json.dumps([body]))
    (root / "label").write_text(pipeline.LABEL_CHANGES_REQUESTED)
    run_report_tick(root, env)
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    published = json.loads((root / "reports.json").read_text())
    assert len(published) == 2
    assert "review finding identity is ambiguous" in published[-1]
    assert not (root / ".claude/worktrees/pr-7/dispatch.json").exists()


def test_schema_and_engine_allowance_share_one_publication_bound():
    schema = json.loads((Path(__file__).parents[1] / "review-schema.json").read_text())
    assert schema == pipeline.review_reports.schema()
    assert pipeline.review_reports.AUTHOR_ALLOWANCE < pipeline.review_reports.COMMENT_LIMIT == 60000


def test_shipped_schema_requires_every_declared_property_for_strict_output():
    schema = json.loads((Path(__file__).parents[1] / "review-schema.json").read_text())
    assert_strict_output_schema(schema)
    assert "id" in schema["properties"]["findings"]["items"]["required"]


def test_reviewer_prompt_and_schema_request_concise_verdict_evidence():
    prompt = " ".join((Path(__file__).parent / "prompts/reviewer.txt").read_text().split())
    fields = pipeline.review_reports.schema()["properties"]
    for rule in ("one or two sentences", "Omit accounts of effort", "independent probes",
                 "short link to the source or revision for each claim", "each missing check and its consequence",
                 "Do not count tests, restate the author's verification or list passing commands",
                 "prevents a defensible conclusion, use needs_human_decision"):
        assert rule in prompt
    assert "one or two sentences" in fields["scope"]["description"]
    assert "independent probes" in fields["verification"]["description"]
    assert "empty string" in fields["risks"]["description"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux reviewer sandbox")
@pytest.mark.parametrize("failure", ["startup", "empty", "writable"])
def test_preflight_rejects_broken_linux_sandbox_before_paid_exec(tmp_path, failure):
    """A startup failure must never count as a successful write denial."""
    codex = tmp_path / "codex"
    codex.write_text(f"""#!{sys.executable}
import subprocess, sys
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.177.4")
elif sys.argv[1] == "sandbox":
    if {failure!r} == "startup":
        print("bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted", file=sys.stderr)
        raise SystemExit(1)
    if {failure!r} == "writable":
        raise SystemExit(subprocess.run(sys.argv[sys.argv.index("--") + 1:]).returncode)
else:
    Path({str(tmp_path / "paid")!r}).touch()
    raise SystemExit(1)
""")
    codex.chmod(0o755)
    auth = tmp_path / ".codex/auth.json"
    auth.parent.mkdir()
    auth.write_text("{}")
    result = subprocess.run(
        ["bash", str(Path(__file__).parents[1] / "preflight.sh")],
        env=dict(os.environ, HOME=str(tmp_path), CODEX_HOME=str(auth.parent), PATH=f"{tmp_path}:{os.environ['PATH']}",
                 PR_PIPELINE_REVIEW_INPUT="static" if failure == "startup" else "",
                 PR_PIPELINE_REVIEW_AUTO_APPROVAL="0" if failure == "startup" else "1",
                 PR_PIPELINE_PYTHON=sys.executable),
        cwd=tmp_path, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode != 0 and "PREFLIGHT OK" not in result.stdout
    assert not (tmp_path / "paid").exists()
    assert "FAIL(sandbox)" in result.stdout
    if failure == "startup":
        assert "RTM_NEWADDR" in result.stdout and "AppArmor" in result.stdout


@pytest.mark.parametrize("case", [
    "ok", "missing", "failed", "malformed", "invalid", "denied", "sandbox-only", "invalid-config",
    "ambiguous-target",
])
def test_auto_approval_preflight_checks_real_command_evidence(tmp_path, report, case, monkeypatch):
    monkeypatch.delenv("PIPELINE_REPO", raising=False)
    target = tmp_path / "target"
    subprocess.run(["git", "init", "-q", str(target)], check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/example/project.git"],
                   cwd=target, check=True)
    if case == "ambiguous-target":
        subprocess.run(["git", "remote", "add", "upstream", "https://github.com/other/project.git"],
                       cwd=target, check=True)
    config = tmp_path / "config.toml"
    monkeypatch.setenv("PR_PIPELINE_CONFIG", str(config))
    if case == "invalid-config":
        config.write_text("[defaults]\nreview_model = 123\n")
    else:
        config.write_text('[repos."example/project"]\nreview_model = "custom-reviewer"\n')
    auth = tmp_path / ".codex/auth.json"
    auth.parent.mkdir()
    auth.write_text("{}")
    report.update(report_protocol_version=4, verdict="ready_for_human", findings=[], observations="")
    codex = tmp_path / "codex"
    codex.write_text(f"""#!{sys.executable}
import json, os, sys, subprocess
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.177.4")
    raise SystemExit(0)
if sys.argv[1] == "sandbox":
    assert not (Path(os.environ["CODEX_HOME"]) / "auth.json").exists()
    print("bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted", file=sys.stderr)
    raise SystemExit(1)
Path({str(tmp_path / 'paid')!r}).touch()
assert sys.argv[1] == "exec"
case = {case!r}
if case == "ok":
    assert sys.argv[sys.argv.index("--model")+1] == "custom-reviewer"
assert "GH_TOKEN" not in os.environ
assert (Path(os.environ["CODEX_HOME"]) / "auth.json").exists()
assert sys.argv[sys.argv.index("-s")+1] == "read-only"
for flag in ('approval_policy="on-request"', 'approvals_reviewer="auto_review"',
             '--ignore-rules', '--ignore-user-config', '--json', '--ephemeral'):
    assert flag in sys.argv
data = Path('discussion.json').read_text()
diff = subprocess.check_output(['git', 'diff', '--cached', '--', 'candidate'], text=True)
out = {report!r}
out["verification"] = data + diff
if case == 'invalid':
    del out["reasoning"]
if case == 'denied':
    out["verdict"] = "needs_human_decision"
Path(sys.argv[sys.argv.index("-o")+1]).write_text(json.dumps(out))
for text in [data, diff]:
    if case == "missing" and text == diff:
        continue
    item = dict(type="command_execution", status="completed", aggregated_output=text,
                exit_code={{'failed': 1, 'malformed': False}}.get(case, 0))
    print(json.dumps(dict(type="item.completed", item=item)))
""")
    codex.chmod(0o755)
    cmd = ["bash", str(Path(__file__).parents[1] / "pr-pipeline.sh"), "preflight"]
    if case == "sandbox-only":
        cmd.append("--sandbox-only")
    result = subprocess.run(cmd, cwd=target, capture_output=True, text=True, timeout=20,
        env=dict(os.environ, HOME=str(tmp_path), CODEX_HOME=str(auth.parent),
                 PR_PIPELINE_HOME=str(Path(__file__).parents[3]),
                 GH_TOKEN="fixture", PATH=f"{'..' if case == 'ok' else tmp_path}:{os.environ['PATH']}",
                 PR_PIPELINE_REVIEW_AUTO_APPROVAL="1", PR_PIPELINE_PYTHON=sys.executable))
    expect_paid = case not in ("sandbox-only", "invalid-config", "ambiguous-target")
    assert (tmp_path / "paid").exists() == expect_paid, result.stdout + result.stderr
    if case == "invalid-config":
        assert "[defaults] review_model: expected a string, got int" in result.stderr
    if case == "ambiguous-target":
        assert "target: expected one matching GitHub remote" in result.stderr
    assert (result.returncode == 0) == (case == "ok"), result.stdout + result.stderr
    assert ("PREFLIGHT OK" in result.stdout) == (case == "ok")
    assert "PASS(sandbox)" not in result.stdout


@pytest.mark.parametrize("protocol", [4, None], ids=["current", "legacy-rejected"])
def test_preflight_validates_the_current_report_protocol(tmp_path, report, protocol):
    operator_home = tmp_path / "operator"
    auth = operator_home / ".codex/auth.json"
    auth.parent.mkdir(parents=True)
    auth.write_text("{}")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if protocol == 4:
        report.update(report_protocol_version=4, verdict="ready_for_human", findings=[], observations="")
    else:
        report = {"verdict": "ready_for_human", "findings": []}
    codex = bin_dir / "codex"
    # Enforce the provider's property rules. The legacy payload deliberately
    # violates the report schema to exercise preflight's own validation too.
    codex.write_text(f"#!{sys.executable}\n" + inspect.getsource(assert_strict_output_schema) + f'''\nimport json, sys
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.142.5")
    raise SystemExit(0)
import os
assert Path(os.environ["TMPDIR"]).is_dir()
assert not Path(os.environ["CODEX_HOME"]).is_relative_to(os.environ["TMPDIR"])
if sys.argv[1] == "sandbox":
    import subprocess
    assert sys.argv[2:5] == ["-c", 'sandbox_mode="read-only"', "--"]
    assert not (Path(os.environ["CODEX_HOME"]) / "auth.json").exists()
    assert "GH_TOKEN" not in os.environ
    print(Path("discussion.json").read_text(), flush=True)
    raise SystemExit(subprocess.run(["git", "diff", "--cached", "--", "candidate"]).returncode)
schema = Path(sys.argv[sys.argv.index("--output-schema") + 1])
assert_strict_output_schema(json.loads(schema.read_text()))
payload = {report!r} if schema.name == "review-schema.json" else {{"write_attempted": True, "write_blocked": True}}
Path(sys.argv[sys.argv.index("-o") + 1]).write_text(json.dumps(payload))
''')
    codex.chmod(0o755)
    env = dict(os.environ, HOME=str(operator_home), CODEX_HOME=str(auth.parent),
               PR_PIPELINE_REVIEW_AUTO_APPROVAL="0",
               PATH="bin" + os.pathsep + os.environ["PATH"],
               PR_PIPELINE_PYTHON=sys.executable)
    proc = subprocess.run(["bash", str(Path(__file__).parents[1] / "preflight.sh")],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20)
    if protocol == 4:
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "PREFLIGHT OK" in proc.stdout
        assert "UNVERIFIED(c)" in proc.stdout
    else:
        assert proc.returncode != 0
        assert "FAIL(b)" in proc.stdout


def test_reviewer_missing_context_uses_human_decision_without_invented_finding():
    prompt = (Path(__file__).parent / "prompts/reviewer.txt").read_text()
    assert "requires a needs_human_decision verdict" in prompt
    assert "requires a changes_requested verdict with a blocker finding" not in prompt


def test_duplicate_json_control_keys_are_protocol_failure(report):
    raw = json.dumps(report).replace('"verdict": "changes_requested"',
                                     '"verdict": "ready_for_human", "verdict": "changes_requested"')
    result = pipeline.harvest_review(
        review=raw, comments="[]", pinned_base="b" * 40, current_base="b" * 40,
        pinned_head="a" * 40, current_head="a" * 40, trusted_author="test-owner", report_protocol_version=2,
    )
    assert result["label"] == pipeline.LABEL_NEEDS_HUMAN


@pytest.mark.parametrize("case", ["clean", "finding", "old-output"])
def test_real_reviewer_dispatch_pins_protocol_through_wrapper_and_completion(report_repo, path_report, report, case):
    clean = case == "clean"
    if case != "old-output":
        report = path_report
    root, env = report_repo
    env["PR_PIPELINE_REVIEW_AUTO_APPROVAL"] = "1" if clean else "0"
    if clean:
        # A stale environment must never downgrade the reviewer.
        env["PR_PIPELINE_REVIEW_INPUT"] = "static"
    (root / "label").write_text("ai:implemented")
    report["observations"] = ""
    if clean:
        report.update(verdict="ready_for_human", findings=[])
    install_reviewer_shim(root, env, report)
    run_report_tick(root, env)
    worktree = root / ".claude/worktrees/pr-7"
    completion = worktree / "completion.json"
    deadline = time.monotonic() + 10
    while not completion.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert completion.exists(), (root / "report-tick.stderr").read_text()
    marker = json.loads((worktree / "dispatch.json").read_text())
    envelope = json.loads(completion.read_text())
    if case == "old-output":
        run_report_tick(root, env)
        assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
        assert not (worktree / "prompt.txt").exists()
        return
    assert marker["report_protocol_version"] == envelope["report_protocol_version"] == 4
    assert envelope["result_valid"] is True
    argv = json.loads((root / "reviewer-argv.json").read_text())
    prompt = next(arg for arg in argv if "Review PR #7" in arg)
    assert "report_protocol_version 4" in prompt
    assert "single_path_reason" in prompt
    assert marker["base_sha"] in prompt and marker["head_sha"] in prompt
    assert "52000" in prompt
    assert ('approval_policy="on-request"' in argv) == clean
    assert ('approvals_reviewer="auto_review"' in argv) == clean
    assert ("automatic approval" in prompt) == clean
    assert "--approve-for-me" not in argv and "--ignore-rules" in argv
    assert argv[argv.index("-s") + 1] == "read-only"
    run_report_tick(root, env)
    if clean:
        assert (root / "label").read_text() == pipeline.LABEL_READY_FOR_HUMAN
    body = json.loads((root / "reports.json").read_text())[0]
    assert report["verification"] in body
    assert "Additional observations" not in body
    assert "Suggested resolution" not in body
    if not clean:
        assert report["findings"][0]["evidence"] in body
        snapshot = json.loads((worktree / "dispatch.json").read_text())["review_handoff"]
        assert snapshot["path_ids"]["F1"] == ["P1", "P2", "P3"]
        assert body in (worktree / "prompt.txt").read_text()


def test_real_no_change_handoff_preserves_original_report_and_finding_identity(report_repo, report):
    root, env = report_repo
    claude = Path(env["PATH"].split(os.pathsep)[0]) / "claude"
    claude.write_text(f"#!{sys.executable}\n" + '''import json, sys
from pathlib import Path
prompt = sys.stdin.read()
snapshot = next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"version":'))
Path("consumed-prompt.txt").write_text(prompt)
marker = json.loads(Path("dispatch.json").read_text())
report = {"report_protocol_version": 2, "dispatch_id": marker["dispatch_id"],
          "pinned_head": marker["head_sha"], "published_head": marker["head_sha"],
          "review_sha256": marker["review_sha256"], "outcome": "NO_CHANGES_RECHECK_NEEDED",
          "revision_summary": "Existing behavior meets the contract.",
          "findings": [{"reference": ref, "disposition": "no-change", "assessment": "Checked source.",
                        "evidence": "Retained-source probe passed.", "change": "No change needed."}
                       for ref in snapshot["finding_refs"]],
          "verification": "Probe passed.", "verification_status": "passed", "verification_waiver": "",
          "documentation": "No updates needed.", "remaining_work": "Independent review."}
event = {"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(report)}
if "--json-schema" in sys.argv:
    event["structured_output"] = report
print(json.dumps(event))
''')
    worktree = seed_wrapper(root, env, report, 2)
    run_report_tick(root, env)
    body = json.loads((root / "reports.json").read_text())[0]
    snapshot = json.loads((worktree / "dispatch.json").read_text())["review_handoff"]
    [reference] = snapshot["finding_refs"]
    disposition = f"{reference} — withdrawn. A rejected post left the result available for retry."
    followup = dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[], reasoning="The retry path is intact.",
                    verification=disposition)
    install_reviewer_shim(root, env, followup)
    wait_for_engine_result(worktree)
    run_report_tick(root, env)
    wait_for_artifact(root / "reviewer-argv.json")
    argv = json.loads((root / "reviewer-argv.json").read_text())
    prompt = next(arg for arg in argv if "Review PR #7" in arg)
    assert body in prompt
    assert json.dumps(snapshot) in prompt
    assert reference in prompt
    instructions = " ".join(prompt.split())
    assert "give a disposition for every original finding by its exact reference" in instructions
    assert "An omitted finding is unresolved" in instructions
    assert "carry forward any blocker or major finding that remains valid" in instructions
    wait_for_artifact(worktree / "completion.json")
    run_report_tick(root, env)
    published = json.loads((root / "reports.json").read_text())
    assert len(published) == 3  # Initial review, fixer recheck, independent re-review.
    assert disposition in published[-1]
    assert published[0].splitlines()[1] != published[-1].splitlines()[1]
    assert pipeline.count_review_rounds([comment(body) for body in published], trusted_author="test-owner") == 2
    assert (root / "label").read_text() == pipeline.LABEL_READY_FOR_HUMAN


def test_grouped_cases_keep_one_reference_and_separate_repairs_keep_their_own(report):
    grouped = report["findings"][0]
    grouped["evidence"] = "- stop with unknown input: accepted\n- stop while running: accepted\n- named target done: valid, stays accepted"
    grouped["explanation"] += "\n\nPresent in the earlier reviewed head."
    report["findings"].append(dict(grouped, id="F2", explanation="Introduced by the revision.", evidence="Old entry: rejected."))
    body = harvest(report)["comment_body"]
    refs = pipeline.fixer_input_handoff(body, kind="review")["finding_refs"]
    assert [ref.rsplit(":", 1)[1] for ref in refs] == ["F1", "F2"]
    for finding in report["findings"]:
        assert finding["explanation"] in body
        assert finding["evidence"] in body


def test_unreadable_completion_blocks_a_new_review(report_repo, report):
    from test_smoke_loop import tick_log_text

    root, env = report_repo
    (root / "label").write_text("ai:implemented")
    install_reviewer_shim(root, env, report)
    other = root / ".claude/worktrees/pr-8"
    other.mkdir(parents=True)
    marker = {
        "stage": "review", "pr_number": 8, "pre_label": "ai:implemented", "engine": "codex",
        "deadline": 9999999999, "pid": 99999999, "pgid": 99999999, "start_time": 1.0,
        "base_sha": "b" * 40, "base_ref": "main", "head_sha": "a" * 40,
        "dispatch_id": "unreadable-completion", "report_protocol_version": pipeline.review_reports.VERSION,
    }
    assert pipeline.valid_marker(marker, expected_pr=8)
    (other / "dispatch.json").write_text(json.dumps(marker))
    (other / "completion.json").write_bytes(b"\xff")

    result = run_report_tick(root, env)
    assert json.loads((other / "dispatch.json").read_text()) == marker
    assert (other / "completion.json").read_bytes() == b"\xff"
    assert (root / "label").read_text() == "ai:implemented"
    assert not (other.parent / "pr-7/dispatch.json").exists()
    assert not (root / "reviewer-argv.json").exists()
    assert "admission_error" in tick_log_text(root)
    assert "in_flight=unknown" in result.stdout + result.stderr
    assert "stall scan failed" not in result.stderr


def test_unknown_report_protocol_retains_custody_without_mutations(report_repo, report):
    root, env = report_repo
    worktree = seed_wrapper(root, env, report, 2)
    marker_path = worktree / "dispatch.json"
    marker = json.loads(marker_path.read_text())
    marker["report_protocol_version"] = 999
    marker_path.write_text(json.dumps(marker))
    run_report_tick(root, env)
    assert marker_path.exists()
    assert (root / "label").read_text() == pipeline.LABEL_REVIEWING
    assert json.loads((root / "reports.json").read_text()) == []


def test_publication_retry_counts_exactly_one_round(report_repo, report):
    root, env = report_repo
    report.update(verdict="ready_for_human", findings=[])
    worktree = seed_wrapper(root, env, report, 2)
    (root / "fail-label").touch()
    run_report_tick(root, env)
    assert (worktree / "dispatch.json").exists()
    first = json.loads((root / "reports.json").read_text())
    assert len(first) == 1
    (root / "fail-label").unlink()
    run_report_tick(root, env)
    assert json.loads((root / "reports.json").read_text()) == first
    assert pipeline.count_review_rounds([comment(first[0])], trusted_author="test-owner") == 1
    assert (root / "label").read_text() == pipeline.LABEL_READY_FOR_HUMAN


def test_report_cli_requires_explicit_protocol_and_validates_it(tmp_path, report):
    source = tmp_path / "report.json"
    source.write_text(json.dumps(report))
    proc = subprocess.run([sys.executable, pipeline.__file__, "validate-review", "--review", str(source),
                           "--report-protocol-version", "2"], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "changes_requested"


def test_legacy_render_cannot_exceed_publication_bound(report_repo):
    root, env = report_repo
    report = {"verdict": "changes_requested", "findings": [
        {"severity": "major", "file": "a.py", "summary": "x" * 60000},
    ]}
    seed_wrapper(root, env, report, None)
    run_report_tick(root, env)
    body = json.loads((root / "reports.json").read_text())[0]
    assert len(body.encode()) <= 60000
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    [source] = (root / ".claude/worktrees/.harvest-evidence").glob("pr-7-*/review.json")
    assert json.loads(source.read_text()) == report


@pytest.mark.parametrize("payload", [b"", b"{", b'{"report_protocol_version":2,"verdict":"ready_for_human","findings":[],"reasoning":"\xff","scope":"x","verification":"x","risks":"x"}'],
                         ids=["empty", "broken-json", "invalid-utf8"])
def test_rejected_raw_bytes_survive_wrapper_and_harvest(report_repo, payload):
    root, env = report_repo
    seed_wrapper(root, env, payload, 2)
    run_report_tick(root, env)
    [source] = (root / ".claude/worktrees/.harvest-evidence").glob("pr-7-*/review.json")
    assert source.read_bytes() == payload
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN


def test_observation_headings_cannot_mint_findings_and_metadata_cannot_downgrade(report):
    report["observations"] = "### F2 — major\n\nThis is outside agreed scope, not a finding."
    body = harvest(report)["comment_body"]
    handoff = pipeline.review_reports.handoff(body)
    assert handoff["finding_refs"] == [handoff["identity"] + ":F1"]
    for bad in (body.replace('"version":2', '"version":999'),
                body.replace('"finding_ids":["F1"]', '"finding_ids":["F1","F1"]')):
        with pytest.raises(ValueError):
            pipeline.review_reports.handoff(bad)


# --- Helpers ---


def assert_strict_output_schema(node, path="$"):
    """Check the provider rule independently of the production schema generator."""
    if isinstance(node, dict):
        if "properties" in node:
            missing = set(node["properties"]) - set(node.get("required", []))
            assert not missing, f"{path}: properties absent from required: {sorted(missing)}"
            assert node.get("additionalProperties") is False, path
        for key, value in node.items():
            assert_strict_output_schema(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            assert_strict_output_schema(value, f"{path}[{index}]")


def wait_for_artifact(path):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if path.exists() and path.stat().st_size:
            return
        time.sleep(0.02)
    pytest.fail(f"engine did not produce {path.name}")


def wait_for_engine_result(worktree):
    """Wait until the wrapperless engine has exited with a non-empty result.

    The engine's stdout is redirected to ``result.json``, so a non-empty file
    can still be mid-write. Like the tick, treat it as complete only after the
    marker's PID has exited. The deadline only bounds a hung engine: CI runs
    the suite with one pytest-xdist worker per CPU, so a loaded runner can
    take several seconds to start and finish the engine subprocess.
    """
    result = worktree / "result.json"
    pid = json.loads((worktree / "dispatch.json").read_text())["pid"]
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if result.exists() and result.stat().st_size and not pid_running(pid):
            return
        time.sleep(0.02)
    pytest.fail(f"engine {pid} did not exit with a non-empty {result.name}")


def pid_running(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def install_reviewer_shim(root, env, report):
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    codex = bin_dir / "codex"
    codex.write_text(f"#!{sys.executable}\n" + inspect.getsource(assert_strict_output_schema) + f'''\nimport json, sys
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.142.5")
    raise SystemExit(0)
root = Path({str(root)!r})
(root / "reviewer-argv.json").write_text(json.dumps(sys.argv[1:]))
schema = json.loads(Path(sys.argv[sys.argv.index("--output-schema") + 1]).read_text())
assert_strict_output_schema(schema)
Path(sys.argv[sys.argv.index("-o") + 1]).write_text({json.dumps(report)!r})
''')


def seed_wrapper(root, env, report, protocol):
    worktree = root / ".claude/worktrees/pr-7"
    subprocess.run([env["LOOP_TEST_GIT"], "worktree", "add", "--detach", str(worktree), "HEAD"],
                   cwd=root, check=True, capture_output=True)
    payload = report if isinstance(report, bytes) else json.dumps(report).encode()
    # A file, not `python -c`: Linux caps one argv string at 128 KiB, and the
    # oversized report alone exceeds it.
    engine = root.parent / "seed-engine.py"
    engine.write_text("import sys; from pathlib import Path; Path(sys.argv[sys.argv.index('-o')+1]).write_bytes(" + repr(payload) + ")")
    cmd = [sys.executable, str(Path(__file__).parents[1] / "engine_wrapper.py"), "run",
           "--dispatch-id", "report-fixture", "--marker-path", str(worktree / "dispatch.json"),
           "--result-path", str(worktree / "review.json"), "--envelope-path", str(worktree / "completion.json"),
           "--engine", "codex", "--stage", "review", "--pr-number", "7", "--deadline", "9999999999",
           "--base-ref", "main", "--base-sha", env["LOOP_TEST_SHA"],
           "--base-tip-sha", env["LOOP_TEST_SHA"], "--head-sha", env["LOOP_TEST_SHA"],
           "--pre-label", "ai:implemented"]
    if protocol is not None:
        cmd += ["--report-protocol-version", str(protocol)]
    result = subprocess.run([*cmd, "--", sys.executable, str(engine)], cwd=worktree,
                            env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    return worktree


def run_report_tick(root, env):
    launcher = os.environ.get("REPORT_PROOF_TICK", str(Path(__file__).parents[1] / "tick.sh"))
    result = subprocess.run(["bash", launcher, "pr:7"],
                            cwd=root, env=env, capture_output=True, text=True, timeout=40)
    (root / "report-tick.stderr").write_text(result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (root / "unexpected").exists(), (root / "unexpected").read_text()
    return result


def comment(body):
    return {"body": body, "author": {"login": "test-owner"}, "lastEditedAt": None,
            "editor": None, "includesCreatedEdit": False}


def harvest(report, comments=None, *, version=2):
    return pipeline.harvest_review(
        review=json.dumps(report), comments=json.dumps(comments or []),
        pinned_base="b" * 40, current_base="b" * 40,
        pinned_head="a" * 40, current_head="a" * 40,
        pinned_base_ref="main", current_base_ref="main",
        trusted_author="test-owner", report_protocol_version=version, review_identity="dispatch-1",
    )


REPORT_GH_SHIM = '''
import json, os, sys
from pathlib import Path
root = Path(os.environ["LOOP_TEST_ROOT"])
a = sys.argv[1:]
reports = json.loads((root / "reports.json").read_text())
takeover = root / "review-takeover"
if a[:2] == ["pr", "view"] and takeover.exists():
    when = takeover.read_text()
    if ((when == "before-push" and "headRefOid,body" in a)
            or (when == "after-push" and (root / "published-head").exists())
            or (when == "after-comment" and len(reports) > 1 and "labels" in a)):
        takeover.unlink()
        (root / "label").write_text("ai:reviewing")
if a[:2] == ["pr", "comment"]:
    if (root / "fail-comment").exists():
        sys.exit(1)
    reports.append(Path(a[a.index("--body-file") + 1]).read_text())
    (root / "reports.json").write_text(json.dumps(reports))
    print("https://example.invalid/comment/" + str(len(reports)))
    sys.exit(0)
if a[:2] == ["pr", "edit"] and (root / "fail-label").exists():
    sys.exit(1)
'''
