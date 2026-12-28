"""Codex-shaped subprocesses through the real tick CLI, worktrees, and harvest."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import pipeline
import tick

from test_smoke_loop import ENGINE_SHIM, loop_repo, write_peer  # noqa: F401
from test_review_reports import (  # noqa: F401
    report, report_repo, install_reviewer_shim, run_report_tick, wait_for_artifact,
)
from test_fixer_reports import original, prepare_fixer  # noqa: F401
from test_verification_cli import offline_tick, run_tick  # noqa: F401


@pytest.mark.parametrize("impl,fix", [
    ("codex", "codex"), ("claude", "codex"), ("codex", "claude"),
])
@pytest.mark.parametrize("stage,target,label,worktree", [
    ("implement", "#7", "ai:available", "issue-7"),
    ("fix", "pr:7", "ai:changes-requested", "pr-7"),
])
def test_tick_passes_disabled_sandbox_only_to_claude(loop_repo, impl, fix, stage, target, label, worktree):
    root, env = loop_repo
    settings = '{"sandbox": {"enabled": false}}'
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write(f"engine_settings='{settings}'\n")
        config.write(f'impl_engine="{impl}"\nfix_engine="{fix}"\n')
    env.update(LOOP_TEST_STAGE=stage, PR_PIPELINE_PYTHON=sys.executable)
    codex = Path(env["PATH"].split(os.pathsep)[0]) / "codex"
    write_peer(codex, 'import os\nos.environ["LOOP_TEST_ENGINE"] = "codex"\n' + ENGINE_SHIM)
    (root / "label").write_text(label)
    (root / "engine-exit").touch()
    command = ["bash", str(Path(__file__).parents[1] / "tick.sh"), target]
    run = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=40)
    assert run.returncode == 0, run.stderr
    wait_for_artifact(root / ".claude/worktrees" / worktree / "result.json")
    calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
    [launch] = [call for call in calls if call[0] in ("claude", "codex")]
    assert launch[0] == (impl if stage == "implement" else fix)
    if launch[0] == "claude":
        assert launch.count("--settings") == launch.count(settings) == 1
        assert launch[launch.index("--settings") + 1] == settings
    else:
        assert "--approve-for-me" in launch
        assert "--settings" not in launch and settings not in launch


@pytest.mark.parametrize("route,settings,mode", [
    ("--fix-engine", "", "dontAsk"),
    ("--fix-engine", '{"sandbox":{"enabled":false}}', "dontAsk"),
    ("--impl-engine", '{"permissions":{"deny":["Bash(false)"]}}', "auto"),
    ("--impl-engine", '{"sandbox":{"enabled":false},"extra":1}', "auto"),
    ("--impl-engine", "{}", "auto"),
    ("--impl-engine", "SETTINGS_FILE", "auto"),
    ("--impl-engine", "private-invalid-text", "auto"),
])
def test_codex_cli_refuses_incompatible_writer_policy(loop_repo, route, settings, mode):
    root, env = loop_repo
    if settings == "SETTINGS_FILE":
        path = root / "settings.json"
        path.write_text('{"sandbox":{"enabled":false}}')
        settings = str(path)
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write(f'permission_mode="{mode}"\nengine_settings={json.dumps(settings)}\n')
    env.update(LOOP_TEST_STAGE="implement", PR_PIPELINE_PYTHON=sys.executable)
    (root / "label").write_text("ai:available")
    command = ["bash", str(Path(__file__).parents[1] / "tick.sh"), "#7", route, "codex"]
    run = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=40)
    assert run.returncode == 3 and "Codex" in run.stderr, run.stderr
    assert "permission_mode" in run.stderr and "engine_settings" in run.stderr
    assert '{"sandbox":{"enabled":false}}' in run.stderr
    if mode == "auto":
        assert settings not in run.stderr
    assert (root / "label").read_text() == "ai:available"
    assert not (root / ".claude/worktrees/issue-7").exists()


@pytest.mark.parametrize("selection", [[], ["#7"], ["--only", "#7"]])
def test_codex_cli_override_reaches_full_targeted_and_only_dispatch(loop_repo, selection):
    root, env = loop_repo
    env.update(LOOP_TEST_STAGE="implement", LOOP_TEST_ENGINE="codex", PR_PIPELINE_PYTHON=sys.executable)
    env.update(ORCA_PANE_KEY="interactive", CMUX_SURFACE_ID="interactive")
    codex = Path(env["PATH"].split(os.pathsep)[0]) / "codex"
    codex.write_text(f"#!{sys.executable}\n" + ENGINE_SHIM)
    (root / "label").write_text("ai:available")
    (root / "engine-exit").touch()
    command = ["bash", str(Path(__file__).parents[1] / "tick.sh"), *selection,
               "--impl-engine", "codex", "--model", "gpt-5.5", "--effort", "high"]
    first = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=40)
    assert first.returncode == 0, first.stderr
    worktree = root / ".claude/worktrees/issue-7"
    wait_for_artifact(worktree / "result.json")
    marker = json.loads((worktree / "dispatch.json").read_text())
    route = json.loads((root / "engine-route.json").read_text())
    assert route["terminal_routes"] == []
    assert route["background_writer"] == "1"
    assert marker["permission_policy"] == "workspace-write with --approve-for-me"
    assert "permission_mode" not in marker and "verify_tools" not in marker
    assert (worktree / ".git").is_file()
    assert subprocess.check_output([env["LOOP_TEST_GIT"], "symbolic-ref", "--short", "HEAD"],
        cwd=worktree, text=True).strip() == "agent/issue-7"
    calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
    [launch] = [call for call in calls if call[0] == "codex"]
    assert "--approve-for-me" in launch and 'model_reasoning_effort="high"' in launch
    assert launch[launch.index("--model") + 1] == "gpt-5.5"
    second = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=40)
    assert second.returncode == 0, second.stderr
    assert (root / "label").read_text() == "ai:needs-human-decision"
    assert not (worktree / "dispatch.json").exists()
    posted = (root / "posted-comment.md").read_text()
    assert "Permission policy at dispatch: workspace-write with --approve-for-me" in posted
    assert "Verification grants at dispatch" not in posted


@pytest.mark.parametrize("stage,tool,entry", [
    ("review", "codex", "tools"),
    ("implement", "node", "tools"),
    ("implement", "codex", ""),
])
def test_tick_keeps_operator_path_in_task_worktree(report_repo, report, stage, tool, entry):
    root, env = report_repo
    fallback = Path(env["PATH"].split(os.pathsep)[0])
    if stage == "review":
        (root / "label").write_text("ai:implemented")
        install_reviewer_shim(root, env, report)
        args, result = ["pr:7"], "pr-7/completion.json"
    else:
        env.update(LOOP_TEST_STAGE="implement", LOOP_TEST_ENGINE="codex")
        (root / "label").write_text("ai:available")
        (root / "engine-exit").touch()
        (fallback / "codex").write_text(f"#!{sys.executable}\n" + ENGINE_SHIM)
        args, result = ["#7", "--impl-engine", "codex"], "issue-7/result.json"

    # Both installations work. Tag the process that runs each version and exec.
    cwd = root if entry else root / "subdir"
    selected = cwd / entry
    selected.mkdir()
    calls = root / "tool-calls"
    launcher = fallback / "codex"
    source = launcher.read_text()
    if tool == "node":
        launcher.write_text("#!/usr/bin/env node\n" + source)
    for location, name in [(selected, "selected"), (fallback, "fallback")]:
        wrapper = location / tool
        wrapper.write_text(f"""#!{sys.executable}
import os, sys
with open({str(calls)!r}, "a") as out:
    print("{name}", sys.argv[{2 if tool == 'node' else 1}], file=out)
""" + ('os.execv(sys.executable, sys.argv)\n' if tool == "node" else source))
        wrapper.chmod(0o755)
    env["PATH"] = entry + os.pathsep + env["PATH"]
    run = subprocess.run(["bash", Path(__file__).parents[1] / "tick.sh", *args],
                         cwd=cwd, env=env, capture_output=True, text=True, timeout=40)
    assert run.returncode == 0, run.stderr
    wait_for_artifact(root / ".claude/worktrees" / result)
    observed = calls.read_text().splitlines()
    assert observed[0] == "selected --version"
    assert observed[-1] == "selected exec"
    assert all(call.startswith("selected ") for call in observed)


@pytest.mark.parametrize("case", ["late-message", "fresh-turn", "untyped-item"])
def test_codex_implementation_after_completed_decision(offline_tick, case):
    root, state, cfg, env = offline_tick
    with cfg.open("a") as config:
        config.write('impl_engine="codex"\n')
    directory = Path(env["PATH"].split(os.pathsep)[0])
    writer = (directory / "claude").read_text().replace("import subprocess", """
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.171.0")
    sys.exit(0)
import subprocess""")
    (directory / "codex").write_text(writer.replace("print(json.dumps(event))",
                                                    decision_then_success(case)))
    run_tick(root, env)
    work = root / ".claude/worktrees/issue-7"
    wait_for_artifact(work / "result.json")
    result = json.loads((work / "result.json").read_text())
    run_tick(root, env)
    data = json.loads(state.read_text())
    accepted = case == "fresh-turn"
    assert (root / "published-head").exists() == accepted
    assert result["turn_completed"] == accepted
    assert result["is_error"] != accepted
    assert data["pr_labels"] == (["ai:implemented"] if accepted else [])
    assert data["labels"] == ([] if accepted else ["ai:needs-human-decision"])


@pytest.mark.parametrize("case", ["mixed", "no-change", "unresolved", "missing", "quota", "nonzero",
                                  "late-message", "untyped-item"])
def test_codex_fixer_cli_preserves_report_and_recovery_contract(report_repo, original, report, case, monkeypatch):
    root, env = report_repo
    prepare_fixer(root, env, original, engine="codex", case=case)
    install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
    env["WEZTERM_PANE"] = "interactive"
    install_writer(env, case)
    run_report_tick(root, env)
    worktree = root / ".claude/worktrees/pr-7"
    wait_for_artifact(worktree / "result.json")
    marker = json.loads((worktree / "dispatch.json").read_text())
    result = json.loads((worktree / "result.json").read_text())
    assert marker["permission_policy"] == "workspace-write with --approve-for-me"
    assert marker["engine"] == result["engine"] == "codex"
    assert marker["report_protocol_version"] == result["report_protocol_version"] == 2
    assert "report_transport" not in marker
    assert "structured_output" not in result
    observation = json.loads((root / "writer-launch.json").read_text())
    assert observation["cwd"] == str(worktree)
    assert observation["pane"] is None
    assert observation["background_writer"] == "1"
    assert observation["detached"] is True
    assert "--approve-for-me" in observation["argv"]
    assert not {"--permission-mode", "--settings", "--allowedTools", "--json-schema"} & set(observation["argv"])
    prompt = (worktree / "prompt.txt").read_text()
    assert "final message must contain only the JSON report" in prompt
    assert "Claude Code collects it" not in prompt
    assert observation["stdin"] and observation["installed_skill"]
    run_report_tick(root, env)
    if case in {"mixed", "no-change"}:
        wait_for_artifact(worktree / "completion.json")
        run_report_tick(root, env)
        assert (root / "label").read_text() == pipeline.LABEL_READY_FOR_HUMAN
    else:
        assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    if case in {"late-message", "untyped-item"}:
        assert result["is_error"] and not result["turn_completed"]
        assert not (root / "published-head").exists()
        assert not (root / "reviewer-argv.json").exists()
    assert (root / "fixer-launches").read_text() == "1"
    assert list((root / ".claude/worktrees/.harvest-evidence").glob("pr-7-*/fix-manifest.json"))
    # A known provider limit outlives this PR's escalation: queued Codex
    # writers of either stage must wait for the cooldown, other domains not.
    monkeypatch.setattr(tick, "WT_ROOT", str(root / ".claude/worktrees"))
    blocked = {(stage, engine): tick._provider_cooldown_blocks_dispatch(
        number=8, stage=stage, engine=engine, tick_log=None)
        for stage in ("implement", "fix") for engine in ("codex", "claude")}
    assert blocked == {key: case == "quota" and key[1] == "codex" for key in blocked}
    if case == "quota":
        state = json.loads((root / ".claude/worktrees/.engine-cooldowns/codex.json").read_text())
        assert state["reason"] == "quota_or_limit" and state["until"] > time.time() + 3000
        published = json.loads((root / "reports.json").read_text())
        assert "quota_or_limit" in published[-1]
    run_report_tick(root, env)
    assert (root / "fixer-launches").read_text() == "1"


def test_codex_implementer_quota_requeues_and_holds_back_the_next_codex_writer(loop_repo):
    root, env = loop_repo
    env.update(LOOP_TEST_STAGE="implement", LOOP_TEST_ENGINE="codex", PR_PIPELINE_PYTHON=sys.executable)
    codex = Path(env["PATH"].split(os.pathsep)[0]) / "codex"
    codex.write_text(f"#!{sys.executable}\n" + ENGINE_SHIM.replace('if engine == "codex":', '''if engine == "codex":
    print(json.dumps({"type": "turn.failed", "error": {"message": "usage limit reached"}}), flush=True)
    raise SystemExit(1)
if False:''', 1))
    (root / "label").write_text("ai:available")
    (root / "engine-exit").touch()
    command = ["bash", str(Path(__file__).parents[1] / "tick.sh"), "#7", "--impl-engine", "codex"]

    def tick_once():
        run = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=40)
        assert run.returncode == 0, run.stderr

    tick_once()
    wait_for_artifact(root / ".claude/worktrees/issue-7/result.json")
    tick_once()  # Transient harvest: requeue and start the codex cooldown.
    assert (root / "label").read_text() == "ai:available"
    tick_once()  # The requeued issue is eligible, but its provider is cooling down.
    assert (root / "label").read_text() == "ai:available"
    state = json.loads((root / ".claude/worktrees/.engine-cooldowns/codex.json").read_text())
    assert state["reason"] == "quota_or_limit" and state["until"] > time.time() + 3000
    calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
    assert sum(call[0] == "codex" for call in calls) == 1


def test_codex_fixer_quota_cooldown_write_failure_retains_custody(report_repo, original, report):
    """The escalation waits until the provider limit is durably recorded."""
    root, env = report_repo
    prepare_fixer(root, env, original, engine="codex", case="quota")
    install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
    install_writer(env, "quota")
    run_report_tick(root, env)
    worktree = root / ".claude/worktrees/pr-7"
    wait_for_artifact(worktree / "result.json")
    before = (worktree / "result.json").read_bytes()
    obstacle = root / ".claude/worktrees/.engine-cooldowns"
    obstacle.write_text("not a directory")
    run_report_tick(root, env)
    assert (worktree / "dispatch.json").is_file()
    assert (worktree / "result.json").read_bytes() == before
    assert (root / "label").read_text() == pipeline.LABEL_FIXING
    assert len(json.loads((root / "reports.json").read_text())) == 1
    obstacle.unlink()
    run_report_tick(root, env)
    assert (root / "label").read_text() == pipeline.LABEL_NEEDS_HUMAN
    assert json.loads((obstacle / "codex.json").read_text())["reason"] == "quota_or_limit"
    events = [json.loads(line) for path in (root / ".claude/worktrees/.tick-log").glob("*.jsonl")
              for line in path.read_text().splitlines()]
    actions = [event.get("action") for event in events]
    assert "cooldown_state_error" in actions and "escalation_cooldown" in actions
    assert (root / "fixer-launches").read_text() == "1"


@pytest.mark.parametrize("fault", ["label", "comment"])
def test_codex_failed_publication_retains_source_for_restart(report_repo, original, report, fault):
    root, env = report_repo
    prepare_fixer(root, env, original, engine="codex")
    install_reviewer_shim(root, env, dict(report, report_protocol_version=4, verdict="ready_for_human", findings=[]))
    install_writer(env, "mixed")
    run_report_tick(root, env)
    worktree = root / ".claude/worktrees/pr-7"
    wait_for_artifact(worktree / "result.json")
    before = (worktree / "result.json").read_bytes()
    fault_path = root / f"fail-{fault}"
    fault_path.touch()
    run_report_tick(root, env)
    assert (worktree / "dispatch.json").is_file()
    assert (worktree / "result.json").read_bytes() == before
    fault_path.unlink()
    run_report_tick(root, env)
    wait_for_artifact(worktree / "completion.json")
    run_report_tick(root, env)
    assert (root / "label").read_text() == pipeline.LABEL_READY_FOR_HUMAN
    assert (root / "fixer-launches").read_text() == "1"


@pytest.mark.parametrize("stage", ["implement", "fix"])
def test_codex_interruption_retains_live_custody_and_archives_after_death(loop_repo, stage):
    root, env = loop_repo
    env.update(LOOP_TEST_STAGE=stage, LOOP_TEST_ENGINE="codex", PR_PIPELINE_PYTHON=sys.executable)
    codex = Path(env["PATH"].split(os.pathsep)[0]) / "codex"
    codex.write_text(f"#!{sys.executable}\n" + ENGINE_SHIM.replace(
        'root = Path(os.environ["LOOP_TEST_ROOT"])',
        'print(json.dumps({"type": "turn.started"}), flush=True)\n'
        'root = Path(os.environ["LOOP_TEST_ROOT"])'))
    kind = "issue" if stage == "implement" else "pr"
    label = root / "label"
    label.write_text("ai:available" if stage == "implement" else "ai:changes-requested")
    command = ["bash", str(Path(__file__).parents[1] / "tick.sh"),
               "#7" if stage == "implement" else "pr:7", "--impl-engine", "codex"]
    worktree = root / f".claude/worktrees/{kind}-7"
    marker_path = worktree / "dispatch.json"
    pgid = None
    try:
        first = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=40)
        assert first.returncode == 0, first.stderr
        marker = json.loads(marker_path.read_text())
        pgid = marker["pgid"]
        deadline = time.monotonic() + 10
        while not (worktree / "heartbeat").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (worktree / "heartbeat").exists()  # Heartbeats use mtime, not content.
        assert (worktree / "result.json").read_bytes() == b""
        # A human hold cannot release an active process or permit a second launch.
        label.write_text("ai:needs-human-decision")
        held = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=40)
        assert held.returncode == 0, held.stderr
        assert marker_path.is_file()
        os.killpg(pgid, signal.SIGKILL)
        time.sleep(0.2)
        recovered = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=40)
        assert recovered.returncode == 0, recovered.stderr
        assert label.read_text() == "ai:needs-human-decision"
        assert not marker_path.exists()
        assert list((root / ".claude/worktrees/.harvest-evidence").glob(f"{kind}-7-*/dispatch.json"))
        calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
        assert sum(call[0] == "codex" for call in calls) == 1
    finally:
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass


# --- Helpers ---


def decision_then_success(case):
    fresh_turn = case != "late-message"
    return f'''
print(json.dumps({{"type": "turn.started"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "NEEDS_HUMAN_DECISION"}}}}))
print(json.dumps({{"type": "turn.completed"}}))
if {fresh_turn}:
    print(json.dumps({{"type": "turn.started"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": event["result"]}}}}))
if {case == 'untyped-item'}:
    print(json.dumps({{"type": "item.completed", "item": {{"text": "NEEDS_HUMAN_DECISION"}}}}))
if {fresh_turn}:
    print(json.dumps({{"type": "turn.completed"}}))
'''


def install_writer(env, case):
    directory = Path(env["PATH"].split(os.pathsep)[0])
    codex = directory / "codex"
    reviewer = codex.with_name("codex-review")
    reviewer.write_text(codex.read_text())
    reviewer.chmod(0o755)
    writer = (directory / "claude").read_text().split("\n", 1)[1]
    stream = decision_then_success(case) if case in {"late-message", "untyped-item"} else '''
if event.get("is_error"):
    print(json.dumps({"type": "turn.failed", "error": {"message": event["result"]}}))
else:
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": event["result"]}}))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 4}}))
'''
    writer = writer.replace("print(json.dumps(event))", stream)
    writer = writer.replace("prompt = sys.stdin.read()", '''prompt = sys.stdin.read()
(root / "writer-launch.json").write_text(json.dumps({
    "argv": sys.argv[1:], "cwd": str(Path.cwd()), "stdin": bool(prompt),
    "pane": os.getenv("WEZTERM_PANE"),
    "background_writer": os.getenv("PR_PIPELINE_BACKGROUND_WRITER"),
    "detached": subprocess.run([os.environ["LOOP_TEST_GIT"], "symbolic-ref", "-q", "HEAD"], capture_output=True).returncode != 0,
    "installed_skill": Path(".agents/skills/pr-pipeline-definition-of-done/definition-of-done/SKILL.md").is_file(),
}))''')
    prefix = f'''import os, sys
if "--output-schema" in sys.argv:
    os.execv({str(reviewer)!r}, [{str(reviewer)!r}, *sys.argv[1:]])
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.171.0")
    raise SystemExit(0)
'''
    codex.write_text(f"#!{sys.executable}\n" + prefix + writer
                     + ("\nraise SystemExit(1)\n" if case == "nonzero" else ""))
