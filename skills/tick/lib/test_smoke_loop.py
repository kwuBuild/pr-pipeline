"""Offline process proof of completion-driven wakes in the real --loop CLI.

Run from the pipeline checkout:
    .venv/bin/python -m pytest skills/tick/lib/test_child_reaping.py skills/tick/lib/test_smoke_loop.py -q
Only external GitHub, fetch, engine, and notification calls are intercepted.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pipeline
import process_control
import pytest

from conftest import PICKUP_SHIM, seed_managed_pr


@pytest.fixture
def loop_repo(tmp_path):
    return make_loop_repo(tmp_path)


def test_loop_pins_codex_choices_while_holds_and_routes_stay_live(loop_repo, tmp_path):
    repo, env = loop_repo
    launcher = ["bash", str(Path(__file__).parents[1] / "tick.sh")]
    prefs = tmp_path / "home/config.toml"
    prefs.write_text('model="gpt-first"\nmodel_reasoning_effort="low"\n')
    env.update(LOOP_TEST_STAGE="implement", LOOP_TEST_ENGINE="codex", CODEX_HOME=str(prefs.parent))
    write_peer(tmp_path / "bin/codex", ENGINE_SHIM)
    config = Path(env["PR_PIPELINE_CONFIG"])
    with config.open("a") as out:
        out.write('impl_engine="codex"\n')
    (repo / "label").write_text("ai:available")
    items = {f"issue:{n}": dict(scope_item(n), title="Other", body="", closedByPullRequestsReferences=[])
             for n in (8, 9)}
    targets = repo / "target-items.json"
    targets.write_text(json.dumps(items))
    preview = subprocess.check_output([*launcher, "config", "--json"], cwd=repo, env=env)
    first = json.loads(preview)["config"]["routes"]["implement"]
    stderr = repo / "loop.stderr"
    with stderr.open("w") as err:
        proc = subprocess.Popen([*launcher, "--loop", "--only", "#7,#8,#9"], cwd=repo, env=env,
                                stdout=err, stderr=err, start_new_session=True)
        try:
            wait_for(lambda: cadence_lines(stderr) and (repo / "engine-started").exists(), proc, stderr, 90)
            prefs.write_text('model="gpt-second"\nmodel_reasoning_effort="high"\n')
            # While this loop is alive a separate checkout reads the new preferences.
            other_root = tmp_path / "other"
            other_root.mkdir()
            other, other_env = make_loop_repo(other_root)
            other_env.update(LOOP_TEST_STAGE="implement", LOOP_TEST_ENGINE="codex", CODEX_HOME=str(prefs.parent))
            write_peer(other_root / "bin/codex", ENGINE_SHIM)
            (other / "label").write_text("ai:available")
            (other / "engine-exit").touch()
            subprocess.run([*launcher, "#7", "--impl-engine", "codex"], cwd=other, env=other_env,
                           check=True, capture_output=True, timeout=90)
            for item in items.values():
                item["labels"] = [{"name": "ai:available"}]
            items["issue:9"]["labels"].append({"name": "ai:needs-human-decision"})
            targets.write_text(json.dumps(items))
            (repo / "engine-started").unlink()
            wake = repo / ".claude/worktrees/.tick-state/wake-request"
            wake.touch()
            wait_for(lambda: len(cadence_lines(stderr)) >= 2, proc, stderr, 90)
            entries = [json.loads(line) for line in tick_log_text(repo).splitlines() if line]
            launches = [e for e in entries if e["action"] == "launch"]
            assert [e["pr"] for e in launches] == [7, 8], stderr.read_text()
            assert any(e["pr"] == 9 and e["reason"] == "human hold label present" for e in entries)
            assert not (repo / ".claude/worktrees/issue-9").exists()
            wait_for(lambda: all((r / "engine-started").exists() for r in (repo, other)), proc, stderr, 30)
            for checkout, count, model, effort in ((repo, 2, "gpt-first", "low"), (other, 1, "gpt-second", "high")):
                calls = [json.loads(line) for line in (checkout / "calls.jsonl").read_text().splitlines()]
                engines = [call for call in calls if call[0] == "codex"]
                assert len(engines) == count
                for argv in engines:
                    assert argv[argv.index("--model") + 1] == model
                    assert f'model_reasoning_effort="{effort}"' in argv
            for event in launches:
                for key in ("model", "effort", "model_source", "effort_source"):
                    assert event["details"][key] == first[key]
            config.write_text(config.read_text().replace('impl_engine="codex"', 'impl_engine="claude"'))
            wake.touch()
            assert proc.wait(timeout=90) == 3, stderr.read_text()
            assert "engine changed" in stderr.read_text()
        finally:
            if proc.poll() is None:
                proc.terminate()
            (repo / "engine-exit").touch()
            proc.wait(timeout=15)


@pytest.mark.parametrize("stage", ["implement", "fix"])
@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_writer_leaves_publication_to_controller(loop_repo, stage, engine):
    repo, env = loop_repo
    env.update(LOOP_TEST_STAGE=stage, LOOP_TEST_ENGINE=engine)
    if engine == "codex":
        codex = Path(env["PATH"].split(os.pathsep)[0]) / "codex"
        codex.write_text(f"#!{sys.executable}\n" + ENGINE_SHIM)
    issue = stage == "implement"
    (repo / "label").write_text("ai:available" if issue else "ai:changes-requested")
    (repo / "engine-exit").touch()
    run = subprocess.run(
        ["bash", str(Path(__file__).parents[1] / "tick.sh"), "#7" if issue else "pr:7",
         "--impl-engine", engine], cwd=repo, env=env, capture_output=True, text=True, timeout=60,
    )
    assert run.returncode == 0, run.stderr
    work = repo / ".claude/worktrees" / ("issue-7" if issue else "pr-7")
    deadline = time.monotonic() + 15
    while not (work / "result.json").exists() or not (work / "result.json").stat().st_size:
        assert time.monotonic() < deadline, run.stderr
        time.sleep(0.05)
    marker = json.loads((work / "dispatch.json").read_text())
    prompt = (work / "prompt.txt").read_text()
    if issue:
        assert "Implementation head:" in prompt
    argv = json.loads((repo / "engine-route.json").read_text())["argv"]
    print(stage, marker["engine"], "push instruction", "git push " in prompt,
          "push grant", any("Bash(git push" in arg for arg in argv))
    assert "git push " not in prompt
    assert "Do not push" in prompt and "What:" in prompt and "Why:" in prompt
    assert marker["base_sha"] in prompt and marker["engine"] == engine
    assert not any("Bash(git push" in arg for arg in argv)
    assert marker["publication"]["remote"] == "origin"
    assert marker["publication"]["branch"] == ("agent/issue-7" if issue else "fix")


@pytest.mark.parametrize("stage, mode, legacy, explicit, override, cross_engine", [
    ("implement", "queue", False, False, True, False),
    ("implement", "target", True, False, True, False),
    ("implement", "target", False, False, False, False),
    ("fix", "target", False, False, True, False),
    ("fix", "loop", True, False, True, False),
    ("fix", "target", False, True, True, False),
    ("fix", "target", False, False, False, False),
    ("fix", "target", False, False, False, True),
])
def test_impl_settings_public_launcher_emits_inherited_or_explicit_route(
    loop_repo, stage, mode, legacy, explicit, override, cross_engine,
):
    repo, env = loop_repo
    env["LOOP_TEST_STAGE"] = stage
    kind = "issue" if stage == "implement" else "pr"
    (repo / "label").write_text("ai:available" if stage == "implement" else "ai:changes-requested")
    config = Path(env["PR_PIPELINE_CONFIG"])
    with config.open("a") as f:
        f.write('impl_model="sonnet"\nimpl_effort="low"\nfix_model=""\nfix_effort=""\n')
    if stage == "fix" and mode == "target" and not cross_engine:
        # Exercise setup persistence before the later per-run override. The
        # saved record uses the legacy schema, which upgrades must still read.
        records = config.parent / "setup-probes/example"
        records.mkdir(parents=True)
        (records / "loop.json").write_text(json.dumps({
            "repo": "example/loop", "impl_engine": "claude", "model": "sonnet",
            "outcome": "pass", "verify_tools": ["python -m pytest:*"],
        }))
        setup = Path(__file__).parents[2] / "setup/setup.sh"
        result = subprocess.run(
            ["bash", str(setup), "write-config", "example/loop", "--login", "test-owner",
             "--permission-mode", "auto", "--verify-tool", "python -m pytest:*"],
            cwd=repo, env=env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
    prefix = "" if legacy else "impl-"
    flags = [f"--{prefix}model", "opus", f"--{prefix}effort", "high"] if override else []
    if cross_engine:
        flags += ["--fix-engine", "claude-ds"]
        env["DEEPSEEK_API_KEY"] = "fixture-key"
    if explicit:
        flags += ["--fix-model", "haiku", "--fix-effort", "max"]
    if mode != "queue":
        flags += ["#7" if stage == "implement" else "pr:7"]
    if mode == "loop":
        flags += ["--loop"]
    launcher = Path(__file__).parents[1] / "pr-pipeline.sh"
    env["PR_PIPELINE_HOME"] = str(Path(__file__).resolve().parents[3])
    stderr = repo / "route.stderr"
    proc = None
    engine_pid = None
    marker = repo / ".claude/worktrees" / f"{kind}-7" / "dispatch.json"
    try:
        with stderr.open("w") as err:
            proc = subprocess.Popen(["bash", str(launcher), "tick", *flags], cwd=repo, env=env,
                                    stdout=err, stderr=err, start_new_session=True)
            deadline = time.monotonic() + 60
            # The shim signals after closing engine-route.json, but the controller
            # may still need to replace the launching lease with the PID.
            while True:
                if (repo / "engine-started").exists() and marker.exists():
                    engine_pid = json.loads(marker.read_text()).get("pid")
                    if engine_pid is not None:
                        break
                assert proc.poll() in (None, 0), stderr.read_text()
                assert time.monotonic() < deadline, stderr.read_text()
                time.sleep(0.05)
            route = json.loads((repo / "engine-route.json").read_text())
            argv = route["argv"]
            expected_model = "haiku" if explicit else "opus" if override else "sonnet"
            if cross_engine:
                expected_model = pipeline.effective_engine_model("claude-ds", "")
            assert argv[argv.index("--model") + 1] == expected_model
            assert route["effort"] == ("max" if explicit else "high" if override else "low")
            assert Path(route["cwd"]) == marker.parent
            assert (marker.parent / ".git").is_file()
            if mode != "loop":
                assert proc.wait(timeout=30) == 0, stderr.read_text()
    finally:
        # The local fixture exits cooperatively; wait for its wrapper to reap
        # it before stopping the controller, rather than signalling a stale PID.
        (repo / "engine-exit").touch()
        if engine_pid is None and marker.exists():
            engine_pid = json.loads(marker.read_text()).get("pid")
        if engine_pid is not None:
            deadline = time.monotonic() + 10
            result = marker.parent / "result.json"
            while time.monotonic() < deadline and not (result.exists() and result.stat().st_size):
                time.sleep(0.05)
        if proc is not None and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)


@pytest.mark.parametrize("cli", [False, True])
def test_impl_settings_conflicts_refuse_public_tick_before_launch(loop_repo, cli):
    repo, env = loop_repo
    env["LOOP_TEST_STAGE"] = "implement"
    (repo / "label").write_text("ai:available")
    flags = ["--impl-model", "sonnet", "--model", "opus"] if cli else []
    if not cli:
        with Path(env["PR_PIPELINE_CONFIG"]).open("a") as f:
            f.write('impl_model="sonnet"\nmodel="opus"\n')
    result = subprocess.run(["bash", str(Path(__file__).parents[1] / "tick.sh"), *flags],
                            cwd=repo, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode != 0 and "conflict" in result.stderr
    assert not (repo / "engine-started").exists()
    assert not (repo / ".claude/worktrees/issue-7/dispatch.json").exists()
    assert (repo / "label").read_text() == "ai:available"


@pytest.mark.parametrize("stage", ["implement", "fix"])
@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_real_loop_wakes_after_child_exit_before_emitted_cadence(loop_repo, stage, engine):
    repo, env = loop_repo
    env["LOOP_TEST_STAGE"] = stage
    env["LOOP_TEST_ENGINE"] = engine
    if engine == "codex":
        codex = Path(env["PATH"].split(os.pathsep)[0]) / "codex"
        codex.write_text(f"#!{sys.executable}\n" + ENGINE_SHIM)
        with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
            config.write('impl_engine="codex"\n')
    kind = "issue" if stage == "implement" else "pr"
    (repo / "label").write_text(
        "ai:available" if stage == "implement" else "ai:changes-requested"
    )
    stderr = repo / "tick.stderr"
    marker_path = repo / ".claude" / "worktrees" / f"{kind}-7" / "dispatch.json"
    proc = None
    engine_pid = None
    try:
        with stderr.open("w") as err:
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).with_name("tick.py")),
                 "--loop", "#7" if kind == "issue" else "pr:7"],
                cwd=repo, env=env, stdout=err, stderr=err, start_new_session=True,
            )
            first = wait_for(lambda: cadence_lines(stderr), proc, stderr, timeout=90)
            cadence_at = time.monotonic()
            assert len(first) == 1
            next_wake = int(re.search(r"next_wake=(\d+)", first[0]).group(1))
            marker = json.loads(marker_path.read_text())
            engine_pid = marker["pid"]
            assert marker["stage"] == stage and marker["pgid"] == engine_pid
            wait_for(lambda: (repo / "engine-started").exists(), proc, stderr, timeout=90)
            # Keep the engine live through one production watcher interval.
            time.sleep(5.5)
            assert len(cadence_lines(stderr)) == 1
            assert marker_path.exists()
            released = time.monotonic()
            (repo / "engine-exit").touch()
            # Production polling is 5s and the nudge floor is 10s. Allow host
            # scheduling overhead; the assertion below still requires an early wake.
            wait_for(lambda: len(cadence_lines(stderr)) >= 2, proc, stderr, timeout=90)
            elapsed = time.monotonic() - released
            assert time.monotonic() - cadence_at < next_wake
            assert (repo / "label").read_text() == "ai:needs-human-decision"
            assert not marker_path.exists(), "harvest must consume the completed fixture"
            unexpected = repo / "unexpected"
            assert not unexpected.exists(), unexpected.read_text()
            calls = [json.loads(line) for line in (repo / "calls.jsonl").read_text().splitlines()]
            assert sum(call[0] == engine for call in calls) == 1
            assert any(
                call[:3] == ["gh", kind, "edit"] and "ai:needs-human-decision" in call
                for call in calls
            )
            entries = [
                json.loads(line)
                for log in (repo / ".claude/worktrees/.tick-log").glob("*.jsonl")
                for line in log.read_text().splitlines()
            ]
            assert any(
                entry["action"] == "harvest" and entry["stage"] == stage
                and entry["details"] == {"classify_state": "complete", "identity": "dead"}
                for entry in entries
            )
            assert any(
                entry["action"] == "engine_result_summary"
                and entry["details"]["sentinel"] == "NEEDS_HUMAN_DECISION"
                for entry in entries
            )
            print(f"{stage}: harvest {elapsed:.2f}s after release; emitted cadence {next_wake}s")
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
        # A failing baseline still has its live fixture engine. Its separate
        # process group must not outlive the test's temporary repository.
        if engine_pid is None and marker_path.exists():
            engine_pid = json.loads(marker_path.read_text()).get("pid")
        if engine_pid:
            try:
                os.killpg(engine_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("stage", ["implement", "fix"])
def test_real_launch_records_the_os_start_time_identity_reads(loop_repo, stage):
    # macOS reports start time in whole seconds. A wall-clock stamp taken after
    # spawn can sit more than the 1s tolerance away and read as PID reuse.
    repo, env = loop_repo
    env["LOOP_TEST_STAGE"] = stage
    kind = "issue" if stage == "implement" else "pr"
    (repo / "label").write_text(
        "ai:available" if stage == "implement" else "ai:changes-requested"
    )
    marker_path = repo / ".claude" / "worktrees" / f"{kind}-7" / "dispatch.json"
    engine_pid = None
    try:
        dispatch = subprocess.run(
            ["bash", str(Path(__file__).parents[1] / "tick.sh"),
             "#7" if kind == "issue" else "pr:7"],
            cwd=repo, env=env, text=True, capture_output=True, timeout=90,
        )
        assert dispatch.returncode == 0, dispatch.stderr
        marker = json.loads(marker_path.read_text())
        engine_pid = marker["pid"]
        # Read the live engine the way the tick does, from a separate process:
        # this suite's guard hides other processes' start times in-process.
        live_start = json.loads(subprocess.run(
            [sys.executable, process_control.__file__, "get-start-time",
             "--pid", str(engine_pid)],
            capture_output=True, text=True, check=True, timeout=30,
        ).stdout)["start_time"]
        if live_start is None:
            pytest.skip("process start time is unreadable on this host")
        assert marker["start_time"] == live_start
    finally:
        if engine_pid is None and marker_path.exists():
            engine_pid = json.loads(marker_path.read_text()).get("pid")
        if engine_pid:
            try:
                os.killpg(engine_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("label", ["ai:ready-for-human", "ai:needs-human-decision", "ai:max-iterations"])
def test_targeted_one_shot_stops_on_first_terminal_tick(loop_repo, label):
    repo, env = loop_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text(label)
    result = subprocess.run(
        ["bash", str(Path(__file__).parents[1] / "tick.sh"), "pr:7"],
        cwd=repo, env=env, capture_output=True, text=True, timeout=90,
    )
    (repo / "terminal-proof.stderr").write_text(result.stderr)
    assert result.returncode == 0, result.stderr
    cadence = [line for line in result.stderr.splitlines() if line.startswith("tick-cadence:")]
    assert len(cadence) == 1, result.stderr
    assert "stop=true" in cadence[0], cadence[0]
    assert "pr #7" in cadence[0] and label in cadence[0], cadence[0]
    assert not (repo / "engine-started").exists()


@pytest.mark.parametrize("target", ["pr:8", "#8"])
def test_real_target_loop_stops_on_next_tick_with_unrelated_engine_live(loop_repo, target):
    repo, env = loop_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:changes-requested")
    script = str(Path(__file__).parents[1] / "tick.sh")
    marker_path = repo / ".claude/worktrees/pr-7/dispatch.json"
    engine_pid = None
    proc = None
    stderr = repo / "target-loop.stderr"
    try:
        dispatch = subprocess.run(["bash", script, "pr:7"], cwd=repo, env=env,
                                  text=True, capture_output=True, timeout=90)
        (repo / "dispatch.stderr").write_text(dispatch.stderr)
        assert dispatch.returncode == 0, dispatch.stderr
        marker = json.loads(marker_path.read_text())
        engine_pid = marker["pid"]
        terminal_number = 8 if target == "pr:8" else 9
        targets = {
            "pr:8": scope_item(8, "ai:parked"),
            "pr:9": scope_item(9, "ai:parked"),
            "issue:8": {**scope_item(8), "closedByPullRequestsReferences": [{
                "number": 9, "id": "PR_9", "url": "https://github.com/example/loop/pull/9",
                "repository": {"name": "loop", "owner": {"login": "example"}},
            }]},
        }
        target_file = repo / "target-items.json"
        target_file.write_text(json.dumps(targets))
        with stderr.open("w") as err:
            proc = subprocess.Popen(["bash", script, "--loop", target], cwd=repo, env=env,
                                    stdout=err, stderr=err, start_new_session=True)
            wait_for(lambda: cadence_lines(stderr), proc, stderr, timeout=90)
            first = cadence_lines(stderr)[0]
            # On failure, show the loop's own log: the cadence line alone
            # cannot say why the live fixture engine was not counted.
            assert "stop=false" in first and "in-flight" in first, (
                first + "\n" + tick_log_text(repo)
            )
            # The emitted cadence is the loop decision; no second target
            # read can change this tick after the summary appears.
            targets[f"pr:{terminal_number}"].update(
                labels=[{"name": "ai:ready-for-human"}], baseRefName="main",
                headRefName="fix", headRefOid=env["LOOP_TEST_SHA"], isCrossRepository=False,
            )
            replacement = repo / "target-items.new"
            replacement.write_text(json.dumps(targets))
            replacement.replace(target_file)
            (repo / ".claude/worktrees/.tick-state/wake-request").touch()
            wait_for(lambda: len(cadence_lines(stderr)) >= 2, proc, stderr, timeout=90)
            proc.wait(timeout=10)
        assert proc.returncode == 0, stderr.read_text()
        lines = cadence_lines(stderr)
        assert len(lines) == 2, stderr.read_text()
        assert "stop=true" in lines[-1] and "ai:ready-for-human" in lines[-1]
        assert f"pr #{terminal_number}" in lines[-1]
        reason = lines[-1].split('reason="', 1)[1][:-1]
        assert f"tick: {reason}" in stderr.read_text()
        entries = [json.loads(line) for log in (repo / ".claude/worktrees/.tick-log").glob("*.jsonl")
                   for line in log.read_text().splitlines()]
        assert any(entry["action"] == "loop_target_stop" and entry["reason"] == reason for entry in entries)
        assert marker_path.exists(), "target stop must retain unrelated engine custody"
        os.kill(engine_pid, 0)
        assert not (repo / "unexpected").exists()
    finally:
        if proc is not None and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
        if engine_pid is None and marker_path.exists():
            engine_pid = json.loads(marker_path.read_text()).get("pid")
        if engine_pid is not None:
            try:
                os.killpg(engine_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_real_alternating_target_ticks_and_queue_keep_separate_streaks(loop_repo):
    repo, env = loop_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:parked")
    (repo / "target-items.json").write_text(json.dumps({"pr:8": scope_item(8, "ai:parked")}))
    script = str(Path(__file__).parents[1] / "tick.sh")
    # A pre-upgrade count has no attributable scope and must not be reused.
    legacy = repo / ".claude/worktrees/.tick-state/quiescent-counter.txt"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("99")
    for target in ("pr:7", "pr:8", "pr:7", "pr:8", "pr:7"):
        result = subprocess.run(["bash", script, target], cwd=repo, env=env,
                                text=True, capture_output=True, timeout=90)
        assert result.returncode == 0, result.stderr
        assert "stop=false" in result.stderr and "not terminal" in result.stderr
    counters = repo / ".claude/worktrees/.tick-state/quiescent-counters"
    assert (counters / "pr-7.txt").read_text() == "3"
    assert (counters / "pr-8.txt").read_text() == "2"
    assert not (counters / "queue.txt").exists()
    for stop in (False, False, True):
        result = subprocess.run(["bash", script], cwd=repo, env=env,
                                text=True, capture_output=True, timeout=90)
        assert result.returncode == 0, result.stderr
        assert f"stop={str(stop).lower()}" in result.stderr
    assert (counters / "pr-7.txt").read_text() == "3"
    assert (counters / "pr-8.txt").read_text() == "2"


@pytest.mark.parametrize("mode", [[], ["--loop"]], ids=["one-shot", "native-loop"])
def test_terminal_tick_uses_its_reported_decision_when_later_reads_fail(loop_repo, mode):
    repo, env = loop_repo
    env["LOOP_TEST_STAGE"] = "fix"
    env["LOOP_TEST_FAIL_AFTER_OBSERVATION"] = "1"
    (repo / "label").write_text("ai:parked")
    (repo / "target-items.json").write_text(json.dumps({
        "pr:8": dict(scope_item(8, "ai:ready-for-human"), baseRefName="main",
                     headRefName="fix", headRefOid=env["LOOP_TEST_SHA"], isCrossRepository=False),
    }))
    stderr = run_until_reported_stop(repo, env, [*mode, "pr:8"])
    lines = [line for line in stderr.splitlines() if line.startswith("tick-cadence:")]
    assert len(lines) == 1 and "stop=true" in lines[0], stderr
    reason = lines[0].split('reason="', 1)[1][:-1]
    if mode:
        assert f"tick: {reason}" in stderr
        entries = [json.loads(line) for log in (repo / ".claude/worktrees/.tick-log").glob("*.jsonl")
                   for line in log.read_text().splitlines()]
        assert any(e["action"] == "loop_target_stop" and e["reason"] == reason for e in entries)
    assert len((repo / "target-observations").read_text().splitlines()) == 1


def test_issue_tick_does_not_finish_when_selected_closing_pr_is_abandoned(loop_repo):
    repo, env = loop_repo
    env["LOOP_TEST_STAGE"] = "fix"
    env["LOOP_TEST_ABANDON_CLOSING_PR"] = "1"
    (repo / "label").write_text("ai:parked")
    (repo / "target-items.json").write_text(json.dumps({
        "issue:8": {**scope_item(8), "closedByPullRequestsReferences": [{
            "number": 9, "id": "PR_9", "url": "https://github.com/example/loop/pull/9",
            "repository": {"name": "loop", "owner": {"login": "example"}},
        }]},
        "pr:9": scope_item(9, "ai:ready-for-human"),
    }))
    result = subprocess.run(
        ["bash", str(Path(__file__).parents[1] / "tick.sh"), "#8"],
        cwd=repo, env=env, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stderr.splitlines() if line.startswith("tick-cadence:")]
    assert len(lines) == 1 and "stop=false" in lines[0], result.stderr
    assert "state unknown" in lines[0]


def test_real_queue_loop_consumes_the_reported_stop_from_a_retained_streak(loop_repo):
    repo, env = loop_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:parked")
    counter = repo / ".claude/worktrees/.tick-state/quiescent-counters/queue.txt"
    counter.parent.mkdir(parents=True)
    counter.write_text("2")
    stderr = run_until_reported_stop(repo, env, ["--loop"])
    lines = [line for line in stderr.splitlines() if line.startswith("tick-cadence:")]
    assert len(lines) == 1 and "stop=true" in lines[0], stderr
    assert "loop stopped after consecutive quiescent heartbeats" in stderr
    assert counter.read_text() == "3"


def test_real_queue_nudge_does_not_satisfy_one_heartbeat_limit(loop_repo):
    repo, env = loop_repo
    env["LOOP_TEST_STAGE"] = "fix"
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write("loop_quiescent_stop_after=1\n")
    (repo / "label").write_text("ai:changes-requested")
    script = str(Path(__file__).parents[1] / "tick.sh")
    stderr = repo / "nudged-queue.stderr"
    marker_path = repo / ".claude/worktrees/pr-7/dispatch.json"
    counter = repo / ".claude/worktrees/.tick-state/quiescent-counters/queue.txt"
    proc = None
    engine_pid = None
    try:
        with stderr.open("w") as err:
            proc = subprocess.Popen(
                ["bash", script, "--loop"], cwd=repo, env=env,
                stdout=err, stderr=err, start_new_session=True,
            )
            wait_for(lambda: cadence_lines(stderr), proc, stderr, timeout=90)
            engine_pid = json.loads(marker_path.read_text())["pid"]
            wait_for(lambda: (repo / "engine-started").exists(), proc, stderr, timeout=90)
            assert "in-flight" in cadence_lines(stderr)[0]
            assert counter.read_text() == "0"
            (repo / "engine-exit").touch()
            wait_for(lambda: len(cadence_lines(stderr)) >= 2, proc, stderr, timeout=90)
            quiet = cadence_lines(stderr)[1]
            assert "stop=false" in quiet and "heartbeat 0/1" in quiet, stderr.read_text()
            assert counter.read_text() == "0"
            assert proc.poll() is None
            assert "loop stopped after consecutive quiescent heartbeats" not in stderr.read_text()
            # End this wait without spending a real 1800-second heartbeat.
            # A subsequent one-shot tick is a qualifying observation.
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
            assert proc.returncode == 0
        result = subprocess.run(
            ["bash", script], cwd=repo, env=env,
            capture_output=True, text=True, timeout=90,
        )
        assert result.returncode == 0, result.stderr
        assert "stop=true" in result.stderr and "heartbeat 1/1" in result.stderr
        assert counter.read_text() == "1"
    finally:
        if proc is not None and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
        if engine_pid is None and marker_path.exists():
            engine_pid = json.loads(marker_path.read_text()).get("pid")
        if engine_pid is not None:
            try:
                os.killpg(engine_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


# --- Helpers ---


def write_peer(path, code):
    if path.name == "git":
        git = shutil.which("git")
        assert git
        offline = path.with_name("git-offline")
        write_git_shim(path, git, offline)
        path = offline
        code = f"git = {git!r}\n" + code
    # The Git and GitHub shims use only the standard library. Skip site
    # discovery on every invocation, leaving engine and tick startup alone.
    flags = " -S" if path.name in {"git-offline", "gh"} else ""
    path.write_text(f"#!{sys.executable}{flags}\n" + code)
    path.chmod(0o755)


def write_git_shim(shim, git, offline):
    """Forward local commands without starting Python for every Git read."""
    # Git options can precede the command. Match the same whole arguments as
    # the remote shim, including when a worker has a scrubbed environment.
    shim.write_text(f'''#!/bin/sh
for arg in "$@"; do
    case "$arg" in
        fetch|push|ls-remote) exec {shlex.quote(str(offline))} "$@" ;;
    esac
done
exec {shlex.quote(git)} "$@"
''')
    shim.chmod(0o755)


def make_loop_repo(tmp_path):
    """Return a consumer checkout and an explicit shim-only environment."""
    repo = tmp_path / "consumer"
    repo.mkdir()
    git = shutil.which("git")
    assert git
    for args in (
        ["init", "-b", "main"],
        ["config", "user.email", "fixture@example.invalid"],
        ["config", "user.name", "Fixture"],
        ["commit", "--allow-empty", "-m", "fixture"],
        ["remote", "add", "origin", "https://github.com/example/loop.git"],
        ["update-ref", "refs/remotes/origin/main", "HEAD"],
        ["update-ref", "refs/remotes/origin/fix", "HEAD"],
    ):
        subprocess.run([git, *args], cwd=repo, check=True, capture_output=True)
    sha = subprocess.check_output([git, "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    seed_managed_pr(repo, "example/loop", 7, sha)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, source in (("gh", GH_SHIM), ("git", GIT_SHIM), ("claude", ENGINE_SHIM),
                         ("codex", VERSION_SHIM), ("osascript", "")):
        write_peer(bin_dir / name, source)
    home = tmp_path / "home"
    home.mkdir()
    config = home / "operator.toml"
    config.write_text(
        '[operator]\nlogin="test-owner"\n[repos."example/loop"]\n'
        'base_ref="main"\nverify_tools=["python -m pytest:*"]\n'
    )
    # Explicit environment keeps credentials and operator overrides out of the
    # fixture. Every executable that could contact a service is a local shim.
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(home),
        "PR_PIPELINE_CONFIG": str(config), "PIPELINE_REPO": "example/loop",
        "LOOP_TEST_ROOT": str(repo), "LOOP_TEST_GIT": git, "LOOP_TEST_SHA": sha,
        "LOOP_TEST_PR_HEAD": "pull/7/head",
        "LOOP_TEST_LABELS": json.dumps(sorted(pipeline.WORKFLOW_LABELS)),
        "LOOP_TEST_REVIEW_MARKER": pipeline.REVIEW_MARKER,
        "LOOP_TEST_REVIEW_BODY": pipeline.render_review_comment(
            verdict="changes_requested", base_sha=sha, head_sha=sha,
            findings=[{"severity": "major", "file": "app.py:1", "summary": "Fix fixture"}],
        ),
    }
    return repo, env


def run_until_reported_stop(repo, env, args):
    """Allow slow CLI startup, then require prompt exit after the cadence line."""
    stderr = repo / "stop.stderr"
    with stderr.open("w") as err:
        proc = subprocess.Popen(
            ["bash", str(Path(__file__).parents[1] / "tick.sh"), *args],
            cwd=repo, env=env, stdout=err, stderr=err, start_new_session=True,
        )
        try:
            wait_for(lambda: cadence_lines(stderr), proc, stderr, timeout=90)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pytest.fail("tick stayed alive after its reported stop:\n" + stderr.read_text())
            assert proc.returncode == 0, stderr.read_text()
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)
    return stderr.read_text()


def install_remote_head(bin_dir, remote="origin"):
    """Supply a remote HEAD for CLI fixtures without a Git server."""
    real_git = shutil.which("git")
    git = bin_dir / "git"
    git.write_text(f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
if args == ["ls-remote", "--exit-code", {remote!r}, "HEAD"]:
    print("a" * 40 + "\\tHEAD")
    sys.exit(0)
os.execv({real_git!r}, ["git", *args])
""")
    git.chmod(0o755)


def scope_item(number, label=None):
    return {"number": number, "state": "OPEN", "author": {"login": "test-owner"},
            "labels": [] if label is None else [{"name": label}]}


def tick_log_text(repo):
    return "\n".join(
        log.read_text() for log in sorted((repo / ".claude/worktrees/.tick-log").glob("*.jsonl"))
    )


def cadence_lines(path):
    return [line for line in path.read_text().splitlines() if line.startswith("tick-cadence:")]


def wait_for(predicate, proc, stderr, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        assert proc.poll() is None, stderr.read_text()
        time.sleep(0.05)
    pytest.fail("loop observation timed out:\n" + stderr.read_text())


GIT_SHIM = '''
import os, sys
args = sys.argv[1:]
if args == ["ls-remote", "--exit-code", "origin", "HEAD"]:
    print(os.environ.get("LOOP_TEST_SHA", "a" * 40) + "\\tHEAD")
    sys.exit(0)
if "fetch" in args:
    if os.environ.get("LOOP_TEST_FETCH_REMOTE"):
        import subprocess
        ref = "fix" if args[-1] == "pull/7/head" else args[-1]
        if os.environ.get("FAIL_FETCH") == ref:
            sys.exit(128)
        sys.exit(subprocess.call([git, "fetch", "-q", os.environ["LOOP_TEST_REMOTE"],
            "+refs/heads/" + ref + ":refs/remotes/origin/" + ref]))
    # Remote refs were seeded in the real local git repository.
    assert args[-2] == "origin" and args[-1] in ("main", "fix", os.environ.get("LOOP_TEST_PR_HEAD")), args
    sys.exit(0)
if "push" in args or "ls-remote" in args:
    import subprocess
    args[args.index("origin")] = os.environ["LOOP_TEST_REMOTE"]
    if "push" in args and "LOOP_TEST_CREATE_RACE" in os.environ:
        # A concurrent creator wins between ls-remote and the leased push.
        subprocess.run([git, "push", *args[-2:]], check=True)
        if os.environ["LOOP_TEST_CREATE_RACE"] == "rejected":
            sys.exit(1)
    subprocess.run([git, *args], check=True)
    if "push" in args:
        import json
        from pathlib import Path
        root = Path(os.environ["LOOP_TEST_ROOT"])
        with (root / "pushes.jsonl").open("a") as log:
            log.write(json.dumps(args) + "\\n")
        head, ref = args[-1].split(":")
        (root / "published-head").write_text(head)
        if ref == "refs/heads/fix":
            subprocess.run([git, "update-ref", "refs/remotes/origin/fix", head], check=True)
        if (root / "interrupt-push").exists():
            os.kill(os.getppid(), 9)
    sys.exit(0)
raise AssertionError(args)
'''

VERSION_SHIM = '''
import sys
assert sys.argv[1:] == ["--version"], sys.argv
print("codex-cli 0.142.5")
'''

ENGINE_SHIM = '''
import json, os, sys, time
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.171.0")
    raise SystemExit(0)
root = Path(os.environ["LOOP_TEST_ROOT"])
engine = os.environ.get("LOOP_TEST_ENGINE", "claude")
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps([engine, *sys.argv[1:]]) + "\\n")
(root / "engine-route.json").write_text(json.dumps({
    "terminal_routes": sorted({"ORCA_PANE_KEY", "CMUX_SURFACE_ID"}.intersection(os.environ)),
    "background_writer": os.getenv("PR_PIPELINE_BACKGROUND_WRITER"),
    "argv": sys.argv[1:], "effort": os.environ.get("CLAUDE_CODE_EFFORT_LEVEL"), "cwd": os.getcwd(),
}))
(root / "engine-started").touch()
(root / "engine-effort").write_text(os.environ.get("CLAUDE_CODE_EFFORT_LEVEL", ""))
while not (root / "engine-exit").exists():
    time.sleep(0.02)
result = "Offline completion fixture\\nNEEDS_HUMAN_DECISION"
event = {"type": "result", "is_error": False}
if os.environ["LOOP_TEST_STAGE"] == "fix":
    marker = json.loads(Path("dispatch.json").read_text())
    report = {
        "report_protocol_version": marker["report_protocol_version"],
        "dispatch_id": marker["dispatch_id"], "pinned_head": marker["head_sha"],
        "published_head": marker["head_sha"], "review_sha256": marker["review_sha256"],
        "outcome": "NEEDS_HUMAN_DECISION", "revision_summary": "Offline completion fixture.",
        "findings": [{"reference": ref, "disposition": "unresolved",
                      "assessment": "This fixture requests an owner decision.",
                      "evidence": "No implementation work was attempted.",
                      "change": "The owner must resolve the finding."}
                     for ref in marker["review_handoff"]["finding_refs"]],
        "verification": "No checks run by this fixture.", "verification_status": "unavailable",
        "verification_waiver": "", "documentation": "No documentation changed.",
        "remaining_work": "Owner decision required."}
    result = json.dumps(report)
    if "--json-schema" in sys.argv:
        event["structured_output"] = report
event["result"] = result
if engine == "codex":
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": result}}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 5}}), flush=True)
else:
    print(json.dumps(event), flush=True)
'''

GH_SHIM = PICKUP_SHIM + '''
import json, os, sys
from pathlib import Path
root = Path(os.environ["LOOP_TEST_ROOT"])
a = sys.argv[1:]
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps(["gh", *a]) + "\\n")
kind = "issue" if os.environ["LOOP_TEST_STAGE"] == "implement" else "pr"
label = (root / "label").read_text()
item = {"number": 7, "title": "Loop fixture", "body": "Fixture contract",
        "state": (root / "pr-state").read_text() if (root / "pr-state").exists() else "OPEN",
        "author": {"login": "test-owner"},
        "labels": [{"name": name} for name in label.splitlines()], "baseRefName": "main", "headRefName": "fix",
        "headRefOid": os.environ["LOOP_TEST_SHA"], "isCrossRepository": False,
        "baseRefOid": os.environ.get("LOOP_TEST_BASE", os.environ["LOOP_TEST_SHA"]),
        "headRepositoryOwner": {"login": "example"},
        "headRepository": {"name": "loop", "nameWithOwner": "example/loop"},
        "closingIssuesReferences": [], "closedByPullRequestsReferences": [], "statusCheckRollup": [],
        "comments": [{"body": os.environ["LOOP_TEST_REVIEW_BODY"]}]}
if (root / "live-body").exists():
    item["body"] = (root / "live-body").read_text()
if (root / "published-head").exists():
    item["headRefOid"] = (root / "published-head").read_text()
    if a[:2] == ["pr", "view"] and "--json" in a and "headRefOid" in a[a.index("--json") + 1]:
        if os.environ.get("LOOP_TEST_INVALID_CONFIRMATION") and "headRepositoryOwner" in a[a.index("--json") + 1]:
            print("{")
            sys.exit(0)
        if (root / "confirm-once").exists() and "headRepositoryOwner" in a[a.index("--json") + 1]:
            (root / "confirm-once").unlink()
        else:
            item.update(json.loads(os.environ.get("LOOP_TEST_POST_PUSH_PR", "{}")))
result = None
if a == ["--version"]:
    print("gh version 2.75.0"); sys.exit(0)
elif a[:2] == ["repo", "view"] and "defaultBranchRef" in a:
    result = {"defaultBranchRef": {"name": "main"}}
elif a[:2] == ["api", "repos/example/loop/branches/fix"]:
    result = {"name": "fix", "protected": (root / "protected").exists(), "commit": {"sha": item["headRefOid"]}}
elif a[:2] == ["api", "graphql"] and "label=ai:available" in a:
    result = available_page([item] if kind == "issue" and "ai:available" in label.splitlines() else [])
elif a[:2] == ["api", "graphql"] and any("blockedBy(" in arg for arg in a):
    number = int(a[-1].split("=", 1)[1])
    issue = item if number == 7 else json.loads((root / "target-items.json").read_text())["issue:%d" % number]
    result = issue_page(issue, "example/loop")
elif a[:2] == ["api", "graphql"] and any("LABELED_EVENT" in value for value in a):
    if (root / "fail-pickup").exists():
        sys.exit(1)
    number = int(a[-1].split("=", 1)[1])
    pr = item if number == 7 else json.loads((root / "target-items.json").read_text())["pr:%d" % number]
    events = json.loads((root / "label-events.json").read_text()) if (root / "label-events.json").exists() else None
    result = pickup_pages(number, [x["name"] for x in pr["labels"]], "test-owner", pr["state"], events)
elif a[:2] == ["api", "graphql"]:
    assert a[2:4] == ["--hostname", "github.com"]
    values = dict(value.split("=", 1) for value in a if "=" in value)
    query = values["query"]
    payload = json.loads((root / "context.json").read_text()) if (root / "context.json").exists() else {
        "pr": item, "issues": {"example/loop#7": {"body": "Original issue"}}}
    def attributed(record, identity):
        if record == "read-failure":
            sys.exit(1)
        return {"id": identity, "url": "https://github.com/example/loop/" + identity,
                "title": "Fixture title", "author": {"login": "test-owner"},
                "lastEditedAt": None, "editor": None, "includesCreatedEdit": False,
                "repository": {"nameWithOwner": repository}, "number": int(values["number"]),
                "timelineItems": {"nodes": [], "filteredCount": 0},
                "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-02T00:00:00Z", **record}
    discussion = payload.get("discussion", {})
    pr_pages = discussion.get("PR", {})
    if "comments" not in pr_pages:
        bodies = [item["comments"][0]["body"]]
        if (root / "reports.json").exists():
            bodies = json.loads((root / "reports.json").read_text())
        pr_pages["comments"] = [[body if isinstance(body, dict) else {
            "id": str(i), "url": "https://example.invalid/" + str(i),
            "body": body, "author": {"login": "test-owner"}, "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z", "lastEditedAt": None, "editor": None,
            "includesCreatedEdit": False} for i, body in enumerate(bodies)]]
    if "--slurp" in a:
        field = "reviews" if "reviews(first:" in query else "comments"
        # Both controller traversals see the same records, even after a concurrent change.
        entries = [node for page in pr_pages.get(field, []) for node in page]
        entries = payload.get("after_discussion", {}).get(field, entries)
        result = []
        for start in range(0, len(entries) or 1, 100):
            nodes = entries[start:start + 100]
            result.append({"data": {"repository": {"pullRequest": {field: {
                "totalCount": len(entries), "nodes": nodes, "pageInfo": {
                    "hasNextPage": start + 100 < len(entries), "endCursor": str(start) if nodes else None}}}}}})
    elif "query Source" in query:
        source_kind = "pullRequest" if "pullRequest(number:" in query else "issue"
        repository = values["owner"] + "/" + values["name"]
        if source_kind == "pullRequest":
            assert repository == "example/loop"
            record = attributed(payload["pr"], "PR")
        else:
            key = repository + "#" + values["number"]
            record = attributed(payload["issues"].get(key, {}), "ISSUE:" + key)
        result = {"data": {"repository": {source_kind: record}}}
    else:
        field = next(name for name in ("closingIssuesReferences", "reviewThreads", "reviews", "comments") if name + "(first:" in query)
        identity = values["id"]
        if field == "closingIssuesReferences":
            pages = [payload["pr"].get(field)]
        else:
            pages = (pr_pages if identity == "PR" else discussion.get(identity, {})).get(field, [[]])
        index = int(values.get("cursor", "0"))
        nodes = pages[index]
        if nodes == "read-failure":
            print("EXCLUDED-page-error", file=sys.stderr)
            sys.exit(1)
        result = {"data": {"node": {field: {"nodes": nodes,
            "totalCount": sum(len(p) for p in pages if isinstance(p, list)), "pageInfo": {
            "hasNextPage": index + 1 < len(pages), "endCursor": str(index + 1)}}}}}
elif a[0] == "api" and "/labels?" in a[1]:
    result = [[{"name": name} for name in json.loads(os.environ["LOOP_TEST_LABELS"])]]
elif a[:2] in (["issue", "list"], ["pr", "list"]):
    result = [item] if a[0] == kind and "--label" in a and a[a.index("--label") + 1] in label.splitlines() and item["state"] == "OPEN" else []
elif a[:2] in (["issue", "view"], ["pr", "view"]) and a[2] != "7":
    targets = json.loads((root / "target-items.json").read_text())
    item = targets[f"{a[0]}:{a[2]}"]
    if a[0] == "pr":
        item.setdefault("baseRefOid", os.environ["LOOP_TEST_SHA"])
    if "closedByPullRequestsReferences" in a and (root / "hide-closing-once").exists():
        (root / "hide-closing-once").unlink()
        item["closedByPullRequestsReferences"] = []
    if a[0] == "pr" and any(arg.startswith("labels,state") for arg in a):
        if os.environ.get("LOOP_TEST_FAIL_AFTER_OBSERVATION") and (root / "target-observations").exists():
            sys.exit(1)
        if os.environ.get("LOOP_TEST_ABANDON_CLOSING_PR"):
            item["state"] = "CLOSED"
    result = item
    label = "\\n".join(x["name"] for x in item["labels"])
elif a[:2] == [kind, "view"]:
    fields = a[a.index("--json") + 1].split(",") if "--json" in a else []
    if fields[:2] == ["labels", "state"]:
        item.update(json.loads(os.environ.get("LOOP_TEST_OBSERVATION", "{}")))
    if fields == ["headRefOid", "body"]:
        if (root / "late-head").exists():
            (root / "published-head").write_text("c" * 40)
        if (root / "late-hold").exists():
            (root / "label").write_text("ai:needs-human-decision")
    if "body" in fields and (root / "published-head").exists() and (root / "fail-retarget").exists():
        item["baseRefName"] = "other"
    result = item
elif a[:2] == ["pr", "edit"] and "--body-file" in a:
    if (root / "fail-body").exists():
        sys.exit(1)
    (root / "live-body").write_text(Path(a[a.index("--body-file") + 1]).read_text())
    sys.exit(0)
elif a[:2] == [kind, "edit"]:
    assert "--add-label" in a, a
    (root / "label").write_text(a[a.index("--add-label") + 1])
    sys.exit(0)
elif a[:2] == [kind, "comment"]:
    if "--body-file" in a:
        (root / "posted-comment.md").write_text(Path(a[a.index("--body-file") + 1]).read_text())
    print("https://example.invalid/comment/1"); sys.exit(0)
else:
    (root / "unexpected").write_text(repr(a))
    raise AssertionError(a)
if "-q" in a:
    query = a[a.index("-q") + 1]
    if query == ".[].number":
        print("\\n".join(str(x["number"]) for x in result))
    elif query == ".labels[].name":
        print(label)
    elif query.startswith(".") and query[1:] in item:
        print(item[query[1:]])
    else:
        (root / "unexpected").write_text(query)
        raise AssertionError(query)
else:
    print(json.dumps(result))
if a[:2] == ["pr", "view"] and a[2] != "7" and any(arg.startswith("labels,state") for arg in a):
    with (root / "target-observations").open("a") as log:
        log.write(json.dumps(result) + "\\n")
'''
