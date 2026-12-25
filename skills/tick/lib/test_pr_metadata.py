"""Authored PR reports through the public tick CLI and revision boundary."""

import json
import re
from pathlib import Path

import pytest

import pipeline
import tick
from conftest import fixer_revision_file, implementer_harvest_decision
from test_review_reports import wait_for_engine_result
from test_verification_cli import offline_tick, run_tick


@pytest.fixture
def authored_report():
    return (
        "## Summary\n- Configure routing without discarding operator choices.\n"
        "- Closes #7\n\n## Why this approach\nKeep the existing controller owner.\n\n"
        "## What changed\n- Structure: configuration feeds dispatch.\n"
        "- Impact:\n  - Stage choices remain explicit.\n"
        "- Branch history: one final commit.\n- Scope: no provider changes.\n\n"
        "### Routing examples\n```md\n## Summary\nCloses #999\n"
        "## Test plan\nkeep  two spaces  \n```\n\n"
        "## Test coverage\nProved at: " + "a" * 40 + "\n"
        + "Evidence detail: exact command and observed result.\n" * 220
        + "\n## Test plan\n- [x] `python3.13 -m pytest skills/ -q`\n\n"
        "## Additional context\nMigration deferred. Also fixes #8.\n"
    )


@pytest.fixture(params=["bullet-to-ordered", "ordered-delimiter", "empty-bullet", "empty-ordered"])
def list_transition_example(request):
    return {
        "bullet-to-ordered": "- Example\n2. ```md\n   Closes #999\n   ```\n",
        "ordered-delimiter": "1. Example\n2) ```md\n   Closes #999\n   ```\n",
        "empty-bullet": "-\n\n  ```md\nCloses #999\n```\n",
        "empty-ordered": "1.\n\n   ```md\nCloses #999\n```\n",
    }[request.param]


@pytest.mark.parametrize("impact", [True, False], ids=["impact-with-tail", "no-impact-bullet"])
def test_cli_preserves_complete_authored_report(offline_tick, authored_report, impact):
    if not impact:
        authored_report = authored_report.replace("- Impact:\n  - Stage choices remain explicit.", "Stage choices remain explicit.")
    root, state, cfg, env = offline_tick
    wt = completed_implementer(root, env)
    title = "feat: configure stage deadlines, engine routing, and loop cadence"
    source = (title + "\r\n\r\n" + authored_report.replace("\n", "\r\n")).encode()
    (wt / ".pr-body.md").write_bytes(source)
    run_tick(root, env)
    live = json.loads(state.read_text())
    assert live["title"] == title
    assert authored_report in live["body"]
    assert "Metadata/layout notice:" not in live["body"]
    assert live["pr_labels"] == ["ai:implemented"]
    assert live["labels"] == []
    records = list((wt.parent / ".pr-publications").glob("*/decision.json"))
    assert len(records) == 1
    assert (records[0].parent / ".pr-body.md").read_bytes() == source
    decision = json.loads(records[0].read_text())
    assert decision["normalizations"] == ["CRLF to LF"]
    assert decision["outcome"] == "authored"
    context = tick._fixer_pr_context({"pr": {"body": live["body"]}, "issues": []})
    assert context is not None
    provenance = context.body_provenance
    assert provenance.summary_closes == 7
    assert provenance.closes == ("#7", "#8", "#999")


def test_missing_sections_preserves_prose_and_title(tmp_path):
    body = "## Summary\nCloses #7\nThe scope and evidence remain authored.\n"
    (tmp_path / ".pr-body.md").write_text("fix: preserve details\n\n" + body)
    args = tick._implementation_pr_create_args(str(tmp_path), 7)
    assert args[args.index("--title") + 1] == "fix: preserve details"
    published = Path(args[args.index("--body-file") + 1]).read_text()
    assert body in published
    assert published.count("Metadata/layout notice:") == 1
    assert "Why this approach, What changed, Test coverage, Test plan" in published
    assert "passed before" not in published


@pytest.mark.parametrize("source,title", [
    (None, "Issue #7: implementation review"),
    (b"", "Issue #7: implementation review"),
    (b"fix: specific title\n\n", "fix: specific title"),
    (b"fix: recover title\n\n\xff", "fix: recover title"),
])
def test_unavailable_body_is_truthful(tmp_path, source, title):
    if source is not None:
        (tmp_path / ".pr-body.md").write_bytes(source)
    args = tick._implementation_pr_create_args(str(tmp_path), 7)
    assert args[args.index("--title") + 1] == title
    body = Path(args[args.index("--body-file") + 1]).read_text()
    assert "Closes #7" in body
    assert "Metadata/layout notice:" in body
    assert "No verification results are claimed" in body
    assert "passed" not in body
    assert "now implemented" not in body


@pytest.mark.parametrize("body,reason", [
    ("## Summary\nCloses #8", "does not match target"),
    ("## Summary\nCloses #7\n- Closes #8", "ambiguous primary closure"),
    ("## Summary\nCloses #7\n" + "x" * 65536, "publication limit"),
    ("## Summary\nCloses #7\n" + "漢" * 22000, "publication limit"),
], ids=["wrong", "ambiguous", "oversized", "utf8-limit"])
def test_cli_invalid_control_escalates_with_source(offline_tick, body, reason):
    root, state, cfg, env = offline_tick
    wt = completed_implementer(root, env)
    source = "fix: retain my report\n\n" + body
    (wt / ".pr-body.md").write_text(source)
    run_tick(root, env)
    live = json.loads(state.read_text())
    assert not live.get("existing_pr")
    assert live["labels"] == ["ai:needs-human-decision"]
    assert reason in "\n".join(live["comments"])
    archives = list((wt.parent / ".harvest-evidence").glob("*/.pr-body.md"))
    assert len(archives) == 1
    assert archives[0].read_text() == source


@pytest.mark.parametrize("failure", ["read", "stage"])
def test_io_failure_retains_custody_and_never_falls_back(tmp_path, monkeypatch, failure, published_implementation):
    import builtins
    root = tmp_path / "worktrees"
    wt = root / "issue-7"
    wt.mkdir(parents=True)
    decision = implementer_harvest_decision(wt, dispatch_id="impl-7")
    (wt / "result.json").write_text(json.dumps({
        "result": f"Implementation head: {'a' * 40}\nIMPLEMENTATION_COMPLETE",
        "is_error": False, "claude_exit_status": 0,
    }))
    source = "fix: title\n\n## Summary\nCloses #7\nExact evidence.\n"
    (wt / ".pr-body.md").write_text(source)
    calls = []
    monkeypatch.setattr(tick, "gh_json", lambda *args: [])
    monkeypatch.setattr(tick, "gh_text", lambda *args: calls.append(args))
    real_open = builtins.open

    def fail_open(path, mode="r", *args, **kwargs):
        name = str(path)
        if (failure == "read" and name.endswith("/.pr-body.md") and "r" in mode
                or failure == "stage" and name.endswith("/.pr-create-body.md") and "w" in mode):
            raise PermissionError("injected metadata I/O failure")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fail_open)
    attempts = tick.Attempts(str(root), "issue-")
    tick._harvest_one_implementer(decision, str(root), attempts=attempts)
    assert calls == []
    assert (wt / "dispatch.json").exists()
    assert (wt / ".pr-body.md").read_text() == source
    assert attempts.read(7) == 1


@pytest.mark.parametrize("closure", ["Closes #7", "- Closes #7", "1. Closes #7"])
def test_presentation_and_fixer_share_closure_contract(tmp_path, authored_report, closure):
    body = authored_report.replace("- Closes #7", closure).replace("## Summary\n", "  ## SUMMARY ###\n", 1)
    assert tick._pr_body_matches_guidelines(body, 7)
    provenance = tick._pr_body_provenance(body, truncated=False)
    replacement = body.replace("Migration deferred.", "Migration stays deferred.")
    (tmp_path / ".pr-body-revision.md").write_text(
        "pr-body-revision: fix-7\npr-body-revision-head: " + "b" * 40 + "\n" + replacement)
    state, published = tick._fixer_body_revision(
        wt_dir=str(tmp_path), dispatch_id="fix-7", current_head="b" * 40,
        provenance=provenance, live_body=body)
    assert state == "ready"
    assert published == replacement.strip()
    assert tick._pr_body_digest(body) != tick._pr_body_digest(body.replace("keep  two spaces", "keep two spaces"))


@pytest.mark.parametrize("human_edit", [False, True])
@pytest.mark.parametrize("missing_primary", [False, True])
def test_cli_create_then_failed_relabel_keeps_human_content(offline_tick, human_edit, missing_primary):
    root, state, cfg, env = offline_tick
    wt = completed_implementer(root, env)
    source = "fix: authored title\n\n## Summary\nCloses #7\nAuthored explanation.\n"
    if missing_primary:
        source = source.replace("Closes #7\n", "")
    (wt / ".pr-body.md").write_text(source)
    data = json.loads(state.read_text())
    data["fail_pr_label"] = True
    state.write_text(json.dumps(data))
    run_tick(root, env)
    data = json.loads(state.read_text())
    first_body = data["body"]
    assert first_body.count("Controller issue reference:") == missing_primary
    assert data["existing_pr"]
    assert (wt / "dispatch.json").exists()
    if human_edit:
        data["body"] = "## Summary\nCloses #7\nHuman explanation.\n"
        data["title"] = "Human title"
    data["fail_pr_label"] = False
    state.write_text(json.dumps(data))
    # Recovery must use the stored notice, never this later stale artifact.
    (wt / ".pr-body.md").write_text("stale title\n\n## Summary\nCloses #99\n")
    run_tick(root, env)
    data = json.loads(state.read_text())
    assert data["body"].count("Metadata/layout notice:") == 1
    assert data["body"].count("Verification unconfigured:") == 1
    if human_edit:
        assert data["title"] == "Human title"
        assert "Human explanation." in data["body"]
        assert "Authored explanation." not in data["body"]
    else:
        assert data["body"] == first_body
    assert not wt.exists()
    calls = [json.loads(line) for line in Path(str(state) + ".calls").read_text().splitlines()]
    assert sum(args[:2] == ["pr", "create"] for args in calls) == 1
    records = list((wt.parent / ".pr-publications").glob("*/.pr-body.md"))
    assert [path.read_text() for path in records] == [source]


def test_fixer_harvest_preserves_context_and_complete_closure_set(tmp_path, authored_report):
    from unittest import mock
    from test_tick import (fixer_harvest_scratch, fixer_harvest_marker,
                           fixer_body_provenance, fixer_revision_file, fixer_harvest_gh)
    wt_root, wt = fixer_harvest_scratch(tmp_path)
    (wt / "dispatch.json").write_text(fixer_harvest_marker(
        pr_body=fixer_body_provenance(authored_report)))
    replacement = authored_report.replace("Migration deferred.", "Migration reviewed and deferred.")
    (wt / ".pr-body-revision.md").write_text(fixer_revision_file(replacement))
    calls, staged = [], []
    with fixer_harvest_gh(calls, staged, live_body=authored_report):
        with mock.patch("tick.cleanup_scratch"):
            tick.harvest_fixers(wt_root=str(wt_root))
    assert "pr edit" in calls
    assert any(replacement.strip() in body for _, body in staged)
    records = list((wt_root / ".pr-publications").glob("pr-*/decision.json"))
    assert len(records) == 1
    assert (records[0].parent / ".pr-body-revision.md").read_text() == fixer_revision_file(replacement)
    assert json.loads(records[0].read_text())["outcome"] == "ready"


def test_shared_prompt_example_uses_the_publication_contract():
    contract = Path(tick._PROMPTS_DIR, "pr-body-contract.md").read_text()
    example = contract.split("```md\n", 1)[1].split("```", 1)[0].replace("#N", "#7")
    assert tick._pr_body_matches_guidelines(example, 7)
    assert not tick._pr_layout_notice(example)
    assert ("test coverage", "### New and changed tests") in tick._pr_document_lines(example)


@pytest.mark.parametrize("name", ["implementer", "reviewer", "fixer"])
def test_each_prompt_includes_the_shared_report_contract_once(name):
    from test_skill_contract import _PROMPT_RENDER_VARIABLES
    contract = Path(tick._PROMPTS_DIR, "pr-body-contract.md").read_text()
    rendered = tick.load_prompt_template(name, _PROMPT_RENDER_VARIABLES[name])
    assert rendered.count(contract) == 1
    assert "exactly these `##` sections" not in rendered


def test_metadata_notice_composes_with_existing_verification_warning(tmp_path):
    body = "## Summary\nCloses #7\nAuthored content.\n"
    warned = pipeline.with_verification_warning(body, required=True)
    (tmp_path / ".pr-body.md").write_text("fix: title\n\n" + warned)
    args = tick._implementation_pr_create_args(str(tmp_path), 7, verification_unconfigured=True)
    published = Path(args[args.index("--body-file") + 1]).read_text()
    assert published.count("Verification unconfigured:") == 1
    assert published.count("Metadata/layout notice:") == 1
    assert tick._with_metadata_notice(published, tick._pr_layout_notice(body)) == published


@pytest.mark.parametrize("failure", ["read", "stage", "retention"])
def test_cli_metadata_io_failure_retries_without_publication(offline_tick, tmp_path, failure):
    from test_smoke_loop import write_peer
    root, state, cfg, env = offline_tick
    wt = completed_implementer(root, env)
    source = b"fix: exact title\r\n\r\n## Summary\r\nCloses #7\r\nEvidence.\r\n"
    (wt / ".pr-body.md").write_bytes(source)
    wrapper = tmp_path / "fault-python"
    write_peer(wrapper, f'''
import builtins, errno, os, runpy, sys
if sys.argv[1:2] == ["-c"]:
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
real_open = builtins.open

def fail_open(path, mode="r", *args, **kwargs):
    name = os.fspath(path) if isinstance(path, (str, bytes, os.PathLike)) else ""
    if ({failure!r} == "read" and name.endswith("/issue-7/.pr-body.md") and "r" in mode
            or {failure!r} == "stage" and name.endswith("/.pr-create-body.md") and "w" in mode
            or {failure!r} == "retention" and "/.pr-publications/" in name and "w" in mode):
        raise OSError(errno.EIO, "injected publication failure")
    return real_open(path, mode, *args, **kwargs)

builtins.open = fail_open
script = sys.argv[1]
sys.argv = sys.argv[1:]
sys.path[0] = os.path.dirname(os.path.abspath(script))
runpy.run_path(script, run_name="__main__")
''')
    run_tick(root, {**env, "PR_PIPELINE_PYTHON": str(wrapper)})
    failed = json.loads(state.read_text())
    assert not failed.get("existing_pr")
    assert failed["labels"] == ["ai:implementing"]
    assert (wt / "dispatch.json").is_file()
    assert (wt / ".pr-body.md").read_bytes() == source
    assert (wt.parent / "issue-7-attempts").read_text().strip() == "1"
    run_tick(root, env)
    recovered = json.loads(state.read_text())
    assert recovered["title"] == "fix: exact title"
    assert recovered["body"].count("Metadata/layout notice:") == 1
    assert recovered["pr_labels"] == ["ai:implemented"]
    assert not wt.exists()


def test_cli_undecodable_report_preserves_title_without_claims(offline_tick):
    root, state, cfg, env = offline_tick
    wt = completed_implementer(root, env)
    source = b"fix: recover this title\n\n\xff"
    (wt / ".pr-body.md").write_bytes(source)
    run_tick(root, env)
    live = json.loads(state.read_text())
    assert live["title"] == "fix: recover this title"
    assert "No verification results are claimed" in live["body"]
    assert "completed the repository verification" not in live["body"]
    assert live["pr_labels"] == ["ai:implemented"]
    assert [p.read_bytes() for p in (wt.parent / ".pr-publications").glob("*/.pr-body.md")] == [source]


@pytest.mark.parametrize("drift", ["body", "head", "hold"])
def test_metadata_notice_guard_preserves_newer_state(tmp_path, monkeypatch, drift, published_implementation):
    old = {"labels": [], "headRefOid": "a" * 40, "body": "Human content.\n"}
    live = dict(old)
    if drift == "body":
        live["body"] = "Later human content.\n"
    elif drift == "head":
        live["headRefOid"] = "b" * 40
    else:
        live["labels"] = [{"name": "ai:needs-human-decision"}]
    writes = []
    monkeypatch.setattr(tick, "gh_json", lambda *args: live)
    monkeypatch.setattr(tick, "gh", lambda *args: writes.append(args))
    verdict = tick._ensure_implementation_warning(
        issue_number=7, number=12, snapshot=old, wt_root=str(tmp_path), dispatch_id="impl-7",
        tick_log=None, verification_unconfigured=False, publisher=published_implementation,
        metadata_notice="> **Metadata/layout notice:** missing sections.")
    assert verdict == ("held" if drift == "hold" else "drifted")
    assert writes == []


def test_missing_publication_record_is_not_a_legacy_handoff(tmp_path):
    body = "## Summary\nCloses #7\nAuthored explanation.\n"
    (tmp_path / ".pr-body.md").write_text("fix: title\n\n" + body)
    tick._implementation_pr_create_args(str(tmp_path), 7)
    record = Path(tick._pr_publication_path(str(tmp_path), 7), "decision.json")
    record.unlink()
    with pytest.raises(OSError):
        tick._implementation_metadata_notice(str(tmp_path), 7)


def test_fixer_empty_body_without_envelope_newline_is_withheld(tmp_path):
    body = "## Summary\nCloses #7\n"
    (tmp_path / ".pr-body-revision.md").write_text(
        "pr-body-revision: fix-7\npr-body-revision-head: " + "b" * 40)
    assert tick._fixer_body_revision(
        wt_dir=str(tmp_path), dispatch_id="fix-7", current_head="b" * 40,
        provenance=tick._pr_body_provenance(body, truncated=False), live_body=body,
    ) == ("invalid", "")


def test_unrepresentable_closure_number_is_rejected_mechanically(tmp_path):
    (tmp_path / ".pr-body.md").write_text(
        "fix: report\n\n## Summary\nCloses #7\nCloses #" + "9" * 5000)
    metadata = tick._read_engine_pr_metadata(str(tmp_path), 7)
    assert metadata.outcome == "invalid"
    assert "ambiguous" in metadata.reason


def test_hash_prefixed_title_is_preserved_independently(tmp_path):
    (tmp_path / ".pr-body.md").write_text(
        "#85: preserve authored reports\n\n## Summary\nCloses #7\nDetails.\n")
    metadata = tick._read_engine_pr_metadata(str(tmp_path), 7)
    assert metadata.title == "#85: preserve authored reports"
    assert metadata.outcome == "authored"


@pytest.mark.parametrize("example", [
    "1.  Example:\n\n    ```md\n    Closes #999\n    ```\n",
    "- Outer\n  1.  Example:\n\n      ~~~md\n      Closes #999\n      ~~~~\n",
    "1. ```md\n   Closes #999\n   ```\n",
    "1.  Outer\n    - Previous sibling\n    - ```md\n      Closes #999\n      ```\n",
    "1.\tExample:\n\n\t```md\n\tCloses #999\n\t```\n",
    "1. Previous item\n 2. ```md\n    Closes #999\n    ```\n",
    "- Example:\n\n     ```md\n  Closes #999\n    ```\n",
], ids=["ordered", "nested-tilde", "marker-fence", "nested-sibling", "tabs", "shifted-sibling", "relative-indent"])
@pytest.mark.parametrize("primary", [False, True], ids=["example-only", "real-primary"])
def test_list_fences_share_primary_authority(tmp_path, example, primary):
    body = "## Summary\n" + ("Closes #7\n" if primary else "Example only.\n") + "\n" + example
    if not primary:
        body = body.replace("#999", "#7")
    published = stage_report(tmp_path, body, primary)
    if not primary:
        return
    context = tick._fixer_pr_context({"pr": {"body": published}, "issues": []})
    provenance = context.body_provenance
    assert provenance.summary_closes == 7
    assert provenance.closes == ("#7", "#999")
    replacement = published + "\nAuthored revision.\n"
    revised = revise_report(tmp_path, published, replacement)
    assert body in revised
    assert "Authored revision." in revised
    # Moving the real primary into an example needs explicit controller authority.
    moved = replacement.replace("Closes #7", "Authored scope", 1)
    moved = re.sub(
        r"(?m)^([ \t]*)Closes #999$",
        lambda match: match[1] + "Closes #7\n" + match[1] + "Closes #999", moved,
    )
    repaired = revise_report(tmp_path, published, moved)
    assert "Controller issue reference:" in repaired


@pytest.mark.parametrize("example", [
    "1.  Example:\n\n    ```md\n    Closes #999\n",
    "- Outer\n  - ```md\n    Closes #999\n",
    "- Example:\nlazy paragraph continuation\n\n    ```md\n    Closes #999\n    ```\n",
    "-\n  ```md\n  Closes #999\n  ```\n",
    "1.  Example:\n\n    ```md\n    ## Test plan\n    Closes #999\n    ```\n",
], ids=["dedent-closes", "nested-dedent", "lazy-continuation", "empty-item", "fenced-heading"])
def test_list_fence_boundaries_preserve_later_primary(example):
    body = "## Summary\n\n" + example + "\nCloses #7\n"
    assert tick._primary_closures(body) == {"7"}
    assert "Test plan" in tick._pr_layout_notice(body)


@pytest.mark.parametrize("repair", ["partial", "complete"])
@pytest.mark.parametrize("warning", [False, True])
def test_cli_fixer_refreshes_current_layout_notice(offline_tick, repair, warning):
    import subprocess
    root, state, cfg, env = offline_tick
    original = "## Summary\nCloses #7\nAuthored explanation.\n"
    original = tick._with_metadata_notice(original, tick._pr_layout_notice(original))
    original = pipeline.with_verification_warning(original, required=warning)
    replacement = original + "\n## Why this approach\nKeep the controller as owner.\n"
    if repair == "complete":
        replacement += "\n## What changed\nPreserve reports.\n## Test coverage\nExact evidence.\n## Test plan\nReview it.\n"
    wt, source = completed_fixer(offline_tick, original, replacement)
    cli = Path(tick.__file__).resolve().parent.parent / "tick.sh"
    result = subprocess.run(["bash", str(cli), "pr:12"], cwd=root, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    live = json.loads(state.read_text())
    published = live["body"]
    assert "Keep the controller as owner." in published, result.stdout + result.stderr
    assert published.count("Metadata/layout notice:") == (repair == "partial")
    assert published.count("Verification unconfigured:") == warning
    assert "sections: Why this approach" not in published
    if repair == "partial":
        assert "sections: What changed, Test coverage, Test plan." in published
    assert live["pr_labels"] == ["ai:revised"]
    records = list((wt.parent / ".pr-publications").glob("pr-*/.pr-body-revision.md"))
    assert [p.read_text() for p in records] == [source]


@pytest.mark.parametrize("embedded", ["prose", "fenced", "custom-prefix", "two-prefixes"])
def test_layout_refresh_preserves_authored_notices(embedded):
    body = "## Summary\nCloses #7\n"
    old = tick._pr_layout_notice(body)
    if embedded == "prose":
        body += "\nExample of the controller notice:\n\n" + old
    elif embedded == "fenced":
        body += "\n```md\n" + old + "\n```\n"
    elif embedded == "custom-prefix":
        body = "> **Metadata/layout notice:** Authored explanation.\n\n" + body
    authored = body + "\n## Why this approach\nPreserve meaning.\n"
    prefixed = old + "\n\n" + (old + "\n\n" if embedded == "two-prefixes" else "") + authored
    current = tick._pr_layout_notice(authored)
    assert tick._with_metadata_notice(prefixed, current) == current + "\n\n" + authored


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize("repair", ["none", "partial", "complete"])
@pytest.mark.parametrize("warning", [False, True])
def test_refresh_layout_notice_after_section_edits(authored_report, newline, repair, warning):
    live, repaired = edited_report(authored_report, newline, repair, warning)
    current = tick._pr_layout_notice(live)
    refreshed = tick._with_metadata_notice(live, current)
    if repair == "complete":
        assert not current
        expected = repaired
    else:
        missing = "What changed, Test coverage, Test plan."
        if repair == "none":
            missing = "Why this approach, " + missing
        assert "sections: " + missing in current
        expected = current + "\n\n" + repaired
    assert refreshed == pipeline.with_verification_warning(expected, required=warning)


@pytest.mark.parametrize("newline,repair,warning", [
    ("\n", "none", False),
    ("\r\n", "partial", True),
    ("\r\n", "complete", False),
])
def test_cli_retry_refreshes_notice_after_human_repairs_sections(
    offline_tick, authored_report, newline, repair, warning,
):
    root, state, cfg, env = offline_tick
    if not warning:
        cfg.write_text(cfg.read_text().replace("verify_tools=[]", 'verify_tools=["sh ./check.sh"]'))
    wt = completed_implementer(root, env)
    (wt / ".pr-body.md").write_text("fix: initial\n\n## Summary\nCloses #7\n")
    data = json.loads(state.read_text())
    data["fail_pr_label"] = True
    state.write_text(json.dumps(data))
    run_tick(root, env)
    data = json.loads(state.read_text())
    assert (wt / "dispatch.json").exists()
    live_body, repaired = edited_report(authored_report, newline, repair, warning)
    data.update(body=live_body, fail_pr_label=False, title="Human title")
    state.write_text(json.dumps(data))
    run_tick(root, env)
    live = json.loads(state.read_text())
    current = tick._pr_layout_notice(repaired)
    assert live["body"].count("Metadata/layout notice:") == bool(current)
    assert current in live["body"]
    assert live["body"].count("Verification unconfigured:") == warning
    assert repaired.rstrip("\n") in live["body"].replace("\r\n", "\n")
    assert live["title"] == "Human title"
    assert live["pr_labels"] == ["ai:implemented"]
    assert not wt.exists()


@pytest.mark.parametrize("prefix,indent", [
    ("Example paragraph\n2. ```md\n", "   "),
    ("Example paragraph\n0) ```md\n", "   "),
    ("- Example paragraph\n  2. ```md\n", "     "),
])
def test_numbered_paragraph_continuation_cannot_hide_fence(prefix, indent):
    closure_indent = "  " if prefix.startswith("-") else ""
    body = ("## Summary\n\n" + prefix + indent + "sample text\n"
            + indent + "```\n\n" + closure_indent + "Closes #7\n")
    assert tick._primary_closures(body) == set()
    assert tick._pr_body_provenance(body, truncated=False) is None


@pytest.mark.parametrize("prefix,indent", [
    ("Example paragraph\n\n2. ```md\n", "   "),
    ("1. Previous item\n2. ```md\n", "   "),
    ("1. Previous item\n   More detail\n2. ```md\n", "   "),
    ("1. Previous item\n 2. ```md\n", "    "),
])
def test_real_numbered_list_fences_keep_later_primary(prefix, indent):
    body = ("## Summary\n\n" + prefix + indent + "Closes #999\n"
            + indent + "```\n\nCloses #7\n")
    assert tick._primary_closures(body) == {"7"}


@pytest.mark.parametrize("body", [
    "Detailed implementation and evidence.\n",
    "## Summary\n\n    Closes #7\n",
    "# Summary\nCloses #7\nDetails without template headings.\n",
    "## Summary\n\nExample paragraph\n2. ```md\n   sample text\n   ```\n\nCloses #7\n",
])
def test_formatted_report_uses_controller_target(tmp_path, body):
    stage_report(tmp_path, body, primary=False)


@pytest.mark.parametrize("replacement", [
    "## Summary\n\nExample paragraph\n2. ```md\n   sample text\n   ```\n\nCloses #7\n",
    "## Summary\n\n    Closes #7\n",
])
def test_fixer_supplies_pinned_primary_after_formatting_change(tmp_path, replacement):
    assert_pinned_revision(tmp_path, replacement, primary=False)


@pytest.mark.parametrize("body", ["# Summary\nCloses #8\n", "Plain prose.\nCloses #7\nCloses #8\n"])
def test_misplaced_conflicting_primary_is_still_invalid(tmp_path, body):
    (tmp_path / ".pr-body.md").write_text("fix: report\n\n" + body)
    metadata = tick._read_engine_pr_metadata(str(tmp_path), 7)
    assert metadata.outcome == "invalid"
    assert "conflicting" in metadata.reason


@pytest.mark.parametrize("paragraph", [
    "`Example paragraph`", "#85 is the issue", "~Approximate example",
    "``inline code``", "####### not a heading",
])
@pytest.mark.parametrize("primary", [False, True], ids=["hidden-primary", "fenced-conflict"])
def test_inline_paragraph_fences_preserve_reference_authority(tmp_path, paragraph, primary):
    body = ("## Summary\n" + ("Closes #7\n" if primary else "") + "\n"
            + paragraph + "\n2. ```md\n   sample text\n   ```\n\n"
            + ("Closes #999\n" if primary else "Closes #7\n"))
    stage_report(tmp_path, body, primary)
    assert_pinned_revision(tmp_path, body, primary)


@pytest.mark.parametrize("example", [
    "- Outer\n  1.  Example:\n\n      ~~~md\n      Closes #999\n      ~~~~\n",
    "1. Example\n2) ```md\n   Closes #999\n   ```\n",
    "`Example paragraph`\n2. ```md\n   sample text\n   ```\n\nCloses #999\n",
], ids=["list-fence", "list-transition", "inline-paragraph"])
@pytest.mark.parametrize("primary", [False, True], ids=["hidden-primary", "fenced-conflict"])
def test_cli_preserves_primary_through_creation_and_revision(offline_tick, example, primary):
    import subprocess
    root, state, cfg, env = offline_tick
    wt = completed_implementer(root, env)
    body = "## Summary\n" + ("Closes #7\n" if primary else "") + "\n" + example
    if not primary:
        body = body.replace("#999", "#7")
    source = "fix: detailed report\n\n" + body
    (wt / ".pr-body.md").write_text(source)
    run_tick(root, env)
    live = json.loads(state.read_text())
    assert live.get("existing_pr"), live
    assert live["title"] == "fix: detailed report"
    assert live["labels"] == []
    [decision] = (wt.parent / ".pr-publications").glob("*/decision.json")
    assert json.loads(decision.read_text())["controller_reference"] is (not primary)
    assert body in live["body"]
    assert ("Controller issue reference:" in live["body"]) != primary
    assert bool(tick._pr_body_provenance(body, truncated=False)) == primary
    assert tick._primary_closures(live["body"]) == {"7"}
    assert live["pr_labels"] == ["ai:implemented"]
    assert [p.read_text() for p in (wt.parent / ".pr-publications").glob("*/.pr-body.md")] == [source]
    # Pin an independently visible report with the same complete directive set.
    original = "## Summary\nCloses #7\nOriginal details.\n"
    if primary:
        original += "\n```md\nCloses #999\n```\n"
    pinned = tick._pr_body_provenance(original, truncated=False)
    _, revision = completed_fixer(offline_tick, original, body)
    cli = Path(tick.__file__).resolve().parent.parent / "tick.sh"
    result = subprocess.run(["bash", str(cli), "pr:12"], cwd=root, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    revised = json.loads(state.read_text())
    assert body.rstrip("\n") in revised["body"], result.stdout + result.stderr
    assert ("Controller issue reference:" in revised["body"]) != primary
    assert tick._primary_closures(revised["body"]) == {"7"}
    assert tick._declared_closures(revised["body"]) == pinned.closes
    assert revised["pr_labels"] == ["ai:revised"]
    records = list((wt.parent / ".pr-publications").glob("pr-*/.pr-body-revision.md"))
    assert [p.read_text() for p in records] == [revision]


@pytest.mark.parametrize("block", ["***", "___", "- - -", "Paragraph\n---", "Paragraph\n==="])
def test_real_block_boundary_allows_following_ordered_list(block):
    body = ("## Summary\n\n" + block
            + "\n2. ```md\n   sample text\n   ```\n\nCloses #7\n")
    assert tick._primary_closures(body) == {"7"}


@pytest.mark.parametrize("prefix", [
    "    ", "\t", "-     ", "1. Previous item\n2.     ", "- Previous item\n-     ",
])
def test_indented_code_does_not_supply_primary_reference(prefix):
    body = "## Summary\n\n" + prefix + "Closes #7\n"
    assert tick._primary_closures(body) == set()
    assert tick._pr_body_provenance(body, truncated=False) is None


@pytest.mark.parametrize("prefix", ["Paragraph\n", "- Paragraph\n  "])
def test_indentation_cannot_interrupt_existing_paragraph(prefix):
    body = "## Summary\n\n" + prefix + "    Closes #7\n"
    assert tick._primary_closures(body) == {"7"}


@pytest.mark.parametrize("primary", [False, True], ids=["hidden-primary", "fenced-conflict"])
def test_list_transitions_use_visible_primary_only(tmp_path, list_transition_example, primary):
    example = list_transition_example if primary else list_transition_example.replace("#999", "#7")
    summary = "## Summary\n" + ("Closes #7\n" if primary else "")
    stage_report(tmp_path, summary + "\n" + example, primary)
    assert_pinned_revision(tmp_path, summary + "Revised report.\n\n" + example, primary)


# --- Helpers ---


def stage_report(tmp_path, body, primary):
    wt = tmp_path / "issue-7"
    wt.mkdir()
    source = "fix: detailed report\n\n" + body
    (wt / ".pr-body.md").write_text(source)
    args = tick._implementation_pr_create_args(str(wt), 7, verification_unconfigured=True)
    assert args[args.index("--title") + 1] == "fix: detailed report"
    [decision] = (tmp_path / ".pr-publications").glob("*/decision.json")
    assert json.loads(decision.read_text())["controller_reference"] is (not primary)
    published = Path(args[args.index("--body-file") + 1]).read_text()
    assert body in published
    assert ("Controller issue reference:" in published) == (not primary)
    assert tick._primary_closures(body) == ({"7"} if primary else set())
    assert bool(tick._pr_body_provenance(body, truncated=False)) == primary
    assert tick._primary_closures(published) == {"7"}
    records = list((tmp_path / ".pr-publications").glob("*/.pr-body.md"))
    assert [p.read_text() for p in records] == [source]
    return published


def revise_report(tmp_path, original, replacement):
    provenance = tick._pr_body_provenance(original, truncated=False)
    head = "b" * 40
    (tmp_path / ".pr-body-revision.md").write_text(
        fixer_revision_file(replacement, dispatch_id="fix-7", head=head))
    verdict, published = tick._fixer_body_revision(
        wt_dir=str(tmp_path), dispatch_id="fix-7", current_head=head,
        provenance=provenance, live_body=original)
    assert verdict == "ready"
    assert tick._declared_closures(published) == provenance.closes
    assert tick._primary_closures(published) == {"7"}
    return published


def assert_pinned_revision(tmp_path, replacement, primary):
    original = "## Summary\nCloses #7\nOriginal report.\n"
    if primary:
        original += "\n```md\nCloses #999\n```\n"
    assert tick._declared_closures(original) == tick._declared_closures(replacement)
    revised = revise_report(tmp_path, original, replacement)
    assert replacement.rstrip("\n") in revised
    assert ("Controller issue reference:" in revised) == (not primary)


def edited_report(authored_report, newline, repair, warning):
    notice = tick._pr_layout_notice("## Summary\nCloses #7\n")
    repaired = "## Summary\nCloses #7\nHuman details with hard break.  \n    Indented continuation.\n"
    if repair == "partial":
        repaired += "\n## Why this approach\nPreserve authorship.\n"
    elif repair == "complete":
        repaired = authored_report
    live = pipeline.with_verification_warning(notice + "\n\n" + repaired, required=warning)
    return live.replace("\n", newline), repaired


def completed_implementer(root, env):
    run_tick(root, env)
    wt = root / ".claude" / "worktrees" / "issue-7"
    wait_for_engine_result(wt)
    return wt


def completed_fixer(offline_tick, original, replacement):
    """Stage a real local revision of PR 12 for controller publication."""
    import subprocess
    import publication
    from conftest import fixer_harvest_marker, fixer_result, seed_managed_pr

    root, state, _, env = offline_tick
    data = json.loads(state.read_text())
    data.update(labels=[], pr_labels=["ai:fixing"], existing_pr=True, body=original, branch="fix")
    state.write_text(json.dumps(data))
    work = root / ".claude/worktrees/pr-12"
    work.parent.mkdir(parents=True, exist_ok=True)
    head = data["head"]

    def git(*args, cwd=root):
        return subprocess.check_output([env["LOOP_TEST_GIT"], *args], cwd=cwd, text=True).strip()

    git("push", env["LOOP_TEST_REMOTE"], f"{head}:refs/heads/fix")
    seed_managed_pr(root, "example/project", 12, head)
    git("worktree", "add", "--detach", str(work), "main")
    git("read-tree", "--reset", "-u", head, cwd=work)
    marker = json.loads(fixer_harvest_marker(
        pid=99999999, pgid=99999999, head_sha=head, base_sha=git("rev-parse", "main"),
        pr_body=tick._pr_body_provenance(original, truncated=False).as_marker_field()))
    marker["publication"]["tree"] = git("write-tree", cwd=work)
    publication.pin(str(work.parent), marker)
    (work / "dispatch.json").write_text(json.dumps(marker))
    (work / "revision").write_text("repair")
    git("add", "revision", cwd=work)
    git("commit", "-qm", "fix: repair\n\nWhat:\nRepair\n\nWhy:\nReview", cwd=work)
    candidate = git("rev-parse", "HEAD", cwd=work)
    (work / "result.json").write_text(fixer_result(pinned=head, candidate=candidate))
    source = fixer_revision_file(replacement, head=candidate)
    (work / ".pr-body-revision.md").write_text(source)
    return work, source
