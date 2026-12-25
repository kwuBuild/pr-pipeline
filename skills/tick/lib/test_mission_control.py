"""The native loop starts Mission Control and reports its address."""
from __future__ import annotations

import http.client
import json
import shutil
import subprocess
import time
from pathlib import Path
from unittest import mock

import pytest
import tick
from test_smoke_loop import loop_repo  # noqa: F401

SKILLS = Path(__file__).resolve().parents[2]
STUB = """import pathlib, sys
with pathlib.Path({calls!r}).open("a") as calls:
    print(*sys.argv[1:], file=calls)
{result}
"""


@pytest.fixture
def quiet_loop(loop_repo, tmp_path):
    """A disposable install whose loop reports a stop after its first tick."""
    repo, env = loop_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:parked")
    counter = repo / ".claude/worktrees/.tick-state/quiescent-counters/queue.txt"
    counter.parent.mkdir(parents=True)
    counter.write_text("2")
    config = Path(env["PR_PIPELINE_CONFIG"])
    config.write_text(config.read_text().replace("mission_control=false\n", ""))
    install = tmp_path / "install"
    shutil.copytree(SKILLS, install / "skills", ignore=shutil.ignore_patterns("__pycache__"))
    return repo, env, install


def test_loop_reports_a_page_that_outlives_it_and_then_exits(quiet_loop):
    repo, env, install = quiet_loop
    script = install / "skills/status/monitor.py"
    source = script.read_text()
    assert "IDLE_EXIT = 3600" in source
    script.write_text(source.replace("IDLE_EXIT = 3600", "IDLE_EXIT = 5"))

    result = run(quiet_loop, "--loop")

    assert result.returncode == 0, result.stderr
    [entry] = entries(repo)
    assert entry["action"] == "mission_control_ready"
    url = entry["details"]["url"]
    assert f"tick: Mission Control: {url}" in result.stderr.splitlines()
    port = int(url.removeprefix("http://127.0.0.1:"))
    state = get(port)
    assert Path(state["root"]) == (repo / ".claude/worktrees").resolve()
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        # A bare connection is not a page view, so it does not extend the page's life.
        if refused(port):
            return
        time.sleep(0.2)
    pytest.fail("Mission Control kept running with no loop and no viewer")


def test_failed_start_is_reported_and_does_not_stop_the_loop(quiet_loop, tmp_path):
    repo, _, install = quiet_loop
    calls = stub(install, tmp_path, 'sys.exit("No port available")')
    result = run(quiet_loop, "--loop")
    assert result.returncode == 0, result.stderr
    assert calls.read_text() == "--background\n"
    assert "tick: Mission Control did not start: No port available" in result.stderr
    assert "loop stopped after consecutive quiescent heartbeats" in result.stderr
    [entry] = entries(repo)
    assert (entry["action"], entry["reason"]) == ("mission_control_failed", "No port available")


@pytest.mark.parametrize("mode", ["one-shot", "disabled", "refused"])
def test_page_is_not_started(quiet_loop, tmp_path, mode):
    repo, env, install = quiet_loop
    calls = stub(install, tmp_path, 'print("http://127.0.0.1:1")')
    config = Path(env["PR_PIPELINE_CONFIG"])
    if mode == "disabled":
        config.write_text(config.read_text() + "mission_control=false\n")
    if mode == "refused":
        config.write_text('[operator]\nlogin="test-owner"\n')
    result = run(quiet_loop, *([] if mode == "one-shot" else ["--loop"]))
    assert result.returncode == (6 if mode == "refused" else 0), result.stderr
    assert not calls.exists() and entries(repo) == []


def test_only_the_first_tick_of_a_loop_starts_the_page(monkeypatch):
    decision = tick.pipeline.compute_next_wake(
        in_flight_count=None, has_actionable_queue=None, at_capacity=None)
    ticks = mock.Mock(side_effect=[tick.TickOutcome(0, decision), tick.TickOutcome(0, decision),
                                   tick.TickOutcome(3)])
    monkeypatch.setattr(tick, "_run_single_tick_locked", ticks)
    monkeypatch.setattr(tick, "_wait_next_tick", lambda *args: (False, True))
    monkeypatch.setattr(tick, "_start_wake_watcher", lambda *args: None)
    assert tick._run_loop_locked(None, "", "") == 3
    assert [call.kwargs["start_mission_control"] for call in ticks.call_args_list] == [True, False, False]


# --- Helpers ---


def run(quiet_loop, *args):
    repo, env, install = quiet_loop
    return subprocess.run(["bash", str(install / "skills/tick/tick.sh"), *args], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=90)


def stub(install, tmp_path, result):
    calls = tmp_path / "monitor-calls"
    (install / "skills/status/monitor.py").write_text(STUB.format(calls=str(calls), result=result))
    return calls


def entries(repo):
    return [entry for log in sorted((repo / ".claude/worktrees/.tick-log").glob("tick-*.jsonl"))
            for entry in map(json.loads, log.read_text().splitlines())
            if entry["action"].startswith("mission_control")]


def get(port):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        client.request("GET", "/api/state")
        return json.loads(client.getresponse().read())
    finally:
        client.close()


def refused(port):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        client.connect()
        return False
    except ConnectionRefusedError:
        return True
    finally:
        client.close()
