"""Offline process proof of ``--only`` through the real ``tick.sh`` CLI.

The same harness also proves the shared pickup rule's planning precedence in
each run mode: the full queue, ``--only``, and a positional target.

Only GitHub, fetch, engine, and notification executables are local shims; the
tick, its git worktrees, markers, admission cap, and harvest are production
code. Run from the pipeline checkout::

    .venv/bin/python -m pytest skills/tick/lib/test_only_smoke.py -q
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pipeline
import pytest

from conftest import PICKUP_SHIM
from test_review_reports import install_reviewer_shim, report, report_repo  # noqa: F401
from test_smoke_loop import ENGINE_SHIM, GIT_SHIM, VERSION_SHIM, group_gone
from test_smoke_loop import cadence_lines, loop_repo, scope_item, wait_for, write_peer  # noqa: F401


TICK_SH = str(Path(__file__).parents[1] / "tick.sh")
EVENTS_SH = str(Path(__file__).parents[2] / "status" / "events.sh")


@pytest.fixture
def only_repo(tmp_path):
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
    ):
        subprocess.run([git, *args], cwd=repo, check=True, capture_output=True)
    sha = subprocess.check_output([git, "rev-parse", "HEAD"], cwd=repo, text=True).strip()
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
        'mission_control=false\n'
        'base_ref="main"\nverify_tools=["python -m pytest:*"]\nmax_in_flight=1\n'
    )
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(home),
        "PR_PIPELINE_CONFIG": str(config), "PIPELINE_REPO": "example/loop",
        "LOOP_TEST_ROOT": str(repo), "LOOP_TEST_GIT": git, "LOOP_TEST_SHA": sha,
        "LOOP_TEST_STAGE": "implement",
        "LOOP_TEST_LABELS": json.dumps(sorted(pipeline.WORKFLOW_LABELS)),
    }
    yield repo, env
    for marker in (repo / ".claude/worktrees").glob("*/dispatch.json"):
        try:
            os.killpg(json.loads(marker.read_text())["pid"], signal.SIGKILL)
        except (ProcessLookupError, KeyError, ValueError, PermissionError):
            pass


@pytest.fixture
def operator(only_repo):
    repo, env = only_repo
    return repo, env, install_launcher(repo, env)


def test_enqueue_wakes_sleeping_loop_and_preserves_workers_and_order(operator):
    repo, env, launcher = operator
    write_items(repo, {
        "issue:5": ["ai:available"], "issue:6": ["ai:available"],
        "pr:7": ["ai:implemented", "ai:needs-human-decision"],
        "issue:8": ["ai:proposed", "ai:available"],
    })
    root = repo / ".claude/worktrees"
    record = root / ".tick-state/loop.json"
    marker = root / "issue-5/dispatch.json"
    with native_loop(repo, env, launcher) as (loop, stderr):
        wait_for(lambda: cadence_lines(stderr), loop, stderr, timeout=60)
        original = json.loads(record.read_text())
        worker = json.loads(marker.read_text())
        assert original["pid"] == loop.pid
        assert original["scope"]["targets"] == ["#5"]
        assert "stop=false" in cadence_lines(stderr)[0]
        linked = repo.parent / "linked checkout"
        subprocess.run(["git", "worktree", "add", "--detach", linked, "HEAD"],
                       cwd=repo, env=env, check=True, capture_output=True)
        result = enqueue(linked, env, launcher, "#6, pr:7, #06, #5, #8")
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [
            "#6 added to the running loop", "pr:7 added to the running loop",
            "#6 already queued", "#5 already implementing", "#8 added to the running loop",
        ]
        targets = ["#5", "#6", "pr:7", "#8"]
        assert json.loads(record.read_text()) == {
            **original, "scope": {"mode": "only", "targets": targets},
        }
        wait_for(lambda: len(cadence_lines(stderr)) >= 2, loop, stderr, timeout=60)
        assert loop.poll() is None
        assert json.loads(marker.read_text()) == worker
        os.kill(worker["pid"], 0)
        assert items(repo)["issue:6"] == ["ai:available"]
        assert any(e["action"] == "only_scope_resolved" and
                   e["details"] == {"only": targets, "scope": targets} for e in log_entries(repo))

        # Completion frees the only slot. The next eligible addition runs
        # through normal dispatch and harvest before the extended list stops.
        (repo / "engine-exit").touch()
        wait_for(lambda: len(cadence_lines(stderr)) >= 3, loop, stderr, timeout=60)
        assert items(repo)["issue:8"] == ["ai:proposed", "ai:available"]
        write_items(repo, {**items(repo), "issue:8": ["ai:needs-human-decision"]})
        assert loop.wait(timeout=60) == 0, stderr.read_text()
        assert not record.exists()
        assert items(repo) == {
            "issue:5": ["ai:needs-human-decision"], "issue:6": ["ai:needs-human-decision"],
            "pr:7": ["ai:implemented", "ai:needs-human-decision"],
            "issue:8": ["ai:needs-human-decision"],
        }
        assert [c[3] for c in calls(repo) if c[1:3] == ["issue", "edit"]
                and c[5] == "ai:implementing"] == ["5", "6"]
        engines = [c for c in calls(repo) if c[0] == "claude"]
        assert [c[c.index("--model") + 1] for c in engines] == ["sonnet", "sonnet"]
        stops = [e for e in log_entries(repo) if e["action"] == "loop_only_stop"]
        assert len(stops) == 1 and "--only #5,#6,pr:7,#8:" in stops[0]["reason"]
        assert not (repo / "unexpected").exists()


def test_concurrent_enqueue_racing_the_final_tick_extends_scope_once(operator):
    repo, env, launcher = operator
    write_items(repo, {"issue:5": ["ai:ready-for-human"], "issue:6": ["ai:available"],
                       "pr:7": ["ai:needs-human-decision"], "issue:8": ["ai:ready-for-human"]})
    pause = repo / "pause-startup"
    pause.touch()
    state = repo / ".claude/worktrees/.tick-state"
    clients = []
    with native_loop(repo, env, launcher, clients) as (loop, stderr):
        wait_for_file(repo / "paused")
        # Freeze the watcher as well, so each wake proves submission before
        # the controller can finish its otherwise terminal first tick.
        loop.send_signal(signal.SIGSTOP)
        invalid = enqueue(repo, env, launcher, "#9,")
        assert invalid.returncode and "empty element" in invalid.stderr
        assert not (state / "wake-request").exists()
        for request in ("#6,pr:7", "pr:7,#8"):
            client = subprocess.Popen([launcher, "enqueue", request], cwd=repo, env=env,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            clients.append(client)
            wait_for_file(state / "wake-request", timeout=10)
            (state / "wake-request").unlink()
        pause.unlink()
        loop.send_signal(signal.SIGCONT)
        receipts = [client.communicate(timeout=45) for client in clients]
        assert all(client.returncode == 0 for client in clients), receipts
        assert [out.splitlines() for out, _ in receipts] == [
            ["#6 added to the running loop", "pr:7 added to the running loop"],
            ["pr:7 already queued", "#8 added to the running loop"],
        ]
        wait_for(lambda: len(cadence_lines(stderr)) >= 2, loop, stderr, timeout=60)
        wait_for_file(repo / "engine-started")
        assert json.loads((state / "loop.json").read_text())["scope"]["targets"] == [
            "#5", "#6", "pr:7", "#8",
        ]
        (repo / "engine-exit").touch()
        assert loop.wait(timeout=60) == 0, stderr.read_text()
        assert ["stop=true" in line for line in cadence_lines(stderr)] == [False, False, True]
        assert len([e for e in log_entries(repo) if e["action"] == "loop_only_stop"]) == 1
        assert len([c for c in calls(repo) if c[0] == "claude"]) == 1


def test_enqueue_issue_and_closing_pr_reaches_one_review_then_fix(report_repo, report):
    repo, env = report_repo
    launcher = install_launcher(repo, env)
    install_reviewer_shim(repo, env, report)
    env["LOOP_TEST_STAGE"] = "fix"
    write_peer(Path(env["PATH"].split(os.pathsep)[0]) / "claude", ENGINE_SHIM)
    (repo / "label").write_text("ai:implemented")
    targets = repo / "target-items.json"
    targets.write_text(json.dumps({
        "issue:5": dict(scope_item(5), closedByPullRequestsReferences=[]),
        "issue:6": dict(scope_item(6), closedByPullRequestsReferences=[{
            "number": 7, "id": "PR_7", "url": "https://github.com/example/loop/pull/7",
            "repository": {"owner": {"login": "example"}, "name": "loop"},
        }]),
    }))
    with native_loop(repo, env, launcher) as (loop, stderr):
        wait_for(lambda: cadence_lines(stderr), loop, stderr, 60)
        data = json.loads(targets.read_text())
        data["issue:5"]["state"] = "CLOSED"
        targets.write_text(json.dumps(data))
        result = enqueue(repo, env, launcher, "#6,pr:7")
        assert result.returncode == 0, result.stderr
        wait_for(lambda: (repo / "engine-started").exists()
                 and (repo / "label").read_text() == "ai:fixing", loop, stderr, 90)
        (repo / "engine-exit").touch()
        assert loop.wait(timeout=90) == 0, stderr.read_text()
        assert (repo / "label").read_text() == "ai:needs-human-decision"
        launches = [(e["stage"], e["pr"]) for e in log_entries(repo) if e["action"] == "launch"]
        assert sorted(launches) == [("fix", 7), ("review", 7)]
        assert "--only #5,#6,pr:7:" in cadence_lines(stderr)[-1]
        assert "stop=true" in cadence_lines(stderr)[-1]


def test_killed_controller_cannot_pass_a_pending_request_to_the_next_loop(operator):
    repo, env, launcher = operator
    write_items(repo, {"issue:5": ["ai:ready-for-human"], "issue:6": ["ai:available"]})
    pause = repo / "pause-startup"
    pause.touch()
    state = repo / ".claude/worktrees/.tick-state"
    argv = [launcher, "tick", "--loop", "--only", "#5"]
    clients = []
    with native_loop(repo, env, launcher, clients) as (loop, stderr):
        wait_for_file(repo / "paused")
        client = subprocess.Popen([launcher, "enqueue", "#6"], cwd=repo, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        clients.append(client)
        wait_for(lambda: list(state.glob("enqueue-*/request")), loop, stderr, 10)
        client.send_signal(signal.SIGSTOP)
        loop.kill()
        loop.wait()
        pause.unlink()
        # Leave the client and its pending request in place over a restart.
        again = subprocess.run(argv, cwd=repo, env=env, capture_output=True, text=True, timeout=60)
        assert again.returncode == 0, again.stderr
        assert list(state.glob("enqueue-*/request"))
        assert "stop=true" in again.stderr and items(repo)["issue:6"] == ["ai:available"]
        client.send_signal(signal.SIGCONT)
        stdout, stderr = client.communicate(timeout=10)
        assert client.returncode == 2 and "unconfirmed" in stderr and not stdout
        assert not list(state.glob("enqueue-*"))


def test_enqueue_refuses_missing_or_malformed_record_without_starting_a_tick(operator):
    repo, env, launcher = operator
    root = repo / ".claude/worktrees"
    result = enqueue(repo, env, launcher, "#6")
    assert result.returncode != 0 and "no live" in result.stderr
    assert not root.exists()
    state = root / ".tick-state"
    state.mkdir(parents=True)
    (state / "loop.json").write_text("{")
    result = enqueue(repo, env, launcher, "#6")
    assert result.returncode != 0 and "record_malformed" in result.stderr
    assert list(state.iterdir()) == [state / "loop.json"]
    assert not calls(repo)


@pytest.mark.parametrize("args,reason", [
    (["--only", "#5"], "no live"), (["--loop"], "full"), (["--loop", "#5"], "positional"),
])
def test_enqueue_refuses_other_running_modes(operator, args, reason):
    repo, env, launcher = operator
    write_items(repo, {"issue:5": ["ai:ready-for-human"]})
    (repo / "pause-startup").touch()
    with subprocess.Popen([launcher, "tick", *args], cwd=repo, env=env) as loop:
        try:
            wait_for_file(repo / "paused")
            result = enqueue(repo, env, launcher, "#6")
            assert result.returncode != 0 and reason in result.stderr and "--loop" in result.stderr
            assert not (repo / ".claude/worktrees/.tick-state/wake-request").exists()
            assert not [c for c in calls(repo) if c[2:3] in (["edit"], ["comment"])]
        finally:
            loop.kill()
            (repo / "pause-startup").unlink()


def test_engine_exit_wait_retries_inconclusive_group_probe(monkeypatch):
    probes = []

    def probe(group, sig):
        probes.append((group, sig))
        if len(probes) == 1:
            raise PermissionError
        raise ProcessLookupError

    monkeypatch.setattr(os, "waitpid", lambda *_: (0, 0))
    monkeypatch.setattr(os, "kill", probe)
    wait_for_engine_exit(12345)
    assert probes == [(-12345, 0), (-12345, 0)]


def test_full_tick_harvests_unlisted_engine_at_capacity_then_dispatches_listed(only_repo):
    repo, env = only_repo
    write_items(repo, {
        "issue:3": ["ai:available"],
        "issue:5": ["ai:available"],
        "issue:6": ["ai:available"],
    })

    # Fill the single slot with an engine for #3, which is not on the later list.
    first = run_tick(repo, env, "--only", "#3")
    assert first.returncode == 0, first.stderr
    marker_3 = repo / ".claude/worktrees/issue-3/dispatch.json"
    assert marker_3.exists()
    assert items(repo)["issue:3"] == ["ai:implementing"]
    wait_for_file(repo / "engine-started")
    (repo / "engine-exit").touch()
    wait_for_engine_exit(json.loads(marker_3.read_text())["pid"])
    calls_before = len(calls(repo))

    second = run_tick(repo, env, "--only", "#5")

    assert second.returncode == 0, second.stderr
    state = items(repo)
    # Global HARVEST reaped the unlisted engine and freed its slot ...
    assert state["issue:3"] == ["ai:needs-human-decision"]
    assert not marker_3.exists()
    # ... so the listed issue was dispatched in the same tick.
    assert state["issue:5"] == ["ai:implementing"]
    assert (repo / ".claude/worktrees/issue-5/dispatch.json").exists()
    # The unlisted pickup item received no read and no write.
    assert state["issue:6"] == ["ai:available"]
    new_calls = calls(repo)[calls_before:]
    mutations = [call for call in new_calls if call[1:3] in (["issue", "edit"], ["pr", "edit"])
                 or call[1:3] in (["issue", "comment"], ["pr", "comment"])]
    repo_flag = ["--repo", "github.com/example/loop"]
    edits = [call for call in mutations if call[2] == "edit"]
    # Exact mutating argv, in order: the unlisted engine's harvest relabel
    # frees the slot before the listed launch claims it.
    assert edits == [
        ["gh", "issue", "edit", "3", "--add-label", "ai:needs-human-decision",
         "--remove-label", "ai:implementing", *repo_flag],
        ["gh", "issue", "edit", "5", "--add-label", "ai:implementing",
         "--remove-label", "ai:available", *repo_flag],
    ]
    assert [call[1:4] for call in mutations if call[2] == "comment"] == [
        ["issue", "comment", "3"],
    ]
    assert not [call for call in new_calls if "6" in call[3:4]], new_calls
    assert not (repo / "unexpected").exists(), (repo / "unexpected").read_text()
    cadence = [line for line in second.stderr.splitlines() if line.startswith("tick-cadence:")]
    assert len(cadence) == 1 and "--only #5" in cadence[0], second.stderr
    entries = log_entries(repo)
    assert any(entry["action"] == "only_scope_resolved"
               and entry["details"] == {"only": ["#5"], "scope": ["#5"]} for entry in entries)


@pytest.mark.parametrize("stage", ["review", "fix"])
def test_mixed_pr_lease_keeps_its_slot_without_blocking_another_issue(only_repo, stage):
    import tick
    from test_comment_trust import ordinary_marker

    repo, env = only_repo
    config = Path(env["PR_PIPELINE_CONFIG"])
    config.write_text(config.read_text().replace("max_in_flight=1", "max_in_flight=2"))
    conflict = ["ai:reviewing", "ai:fixing"]
    write_items(repo, {"pr:12": conflict, "issue:5": ["ai:available"], "issue:6": ["ai:available"]})
    root = repo / ".claude/worktrees"
    path = root / "pr-12/dispatch.json"
    path.parent.mkdir(parents=True)
    owner = tick._REVIEWER_CONFIG if stage == "review" else tick._FIXER_CONFIG
    marker = ordinary_marker(owner, env["LOOP_TEST_SHA"], lease=True)
    path.write_text(json.dumps(marker))
    attempts = tick.Attempts(str(root))
    attempts.incr(12)
    cursor = mark(repo, env)
    result = run_tick(repo, env, "--only", "#5,#6")
    try:
        assert result.returncode == 0, result.stderr
        assert items(repo)["pr:12"] == conflict
        assert json.loads(path.read_text()) == marker and attempts.read(12) == 1
        assert not [c for c in calls(repo) if c[1:3] in (["pr", "edit"], ["pr", "comment"])]
        assert items(repo)["issue:5"] == ["ai:implementing"], result.stderr
        assert items(repo)["issue:6"] == ["ai:available"]
        assert (root / "issue-5/dispatch.json").exists()
        assert "PR #12" in result.stderr and "conflicting workflow labels" in result.stderr
        assert any(e["action"] == "workflow_conflict" and e["pr"] == 12 for e in log_entries(repo))
        feed = subprocess.check_output(
            ["bash", EVENTS_SH, "--milestones", "--cursor", cursor, "pr:12"],
            cwd=repo, env=env, text=True, timeout=30)
        assert "conflicting workflow labels" in feed and "resolve the labels" in feed
        assert all(label in feed for label in conflict)
        assert not (repo / "unexpected").exists()
    finally:
        (repo / "engine-exit").touch()
        worker = root / "issue-5/dispatch.json"
        if worker.exists():
            wait_for_engine_exit(json.loads(worker.read_text())["pid"])


@pytest.mark.parametrize("stage", ["review", "fix"])
@pytest.mark.parametrize("record,scope", [
    ("terminal", "#5"), ("terminal", "#5,pr:12"), ("lease", "#5"), ("lease", "#5,pr:12"),
])
def test_confirmed_pr_conflict_does_not_keep_a_settled_list_polling(only_repo, stage, record, scope):
    import tick
    from test_comment_trust import ordinary_marker, pending_terminal_decision

    repo, env = only_repo
    before = {"pr:12": ["ai:fixing", "ai:reviewing"], "issue:5": ["ai:ready-for-human"]}
    write_items(repo, before)
    root = repo / ".claude/worktrees"
    root.mkdir(parents=True)
    owner = tick._REVIEWER_CONFIG if stage == "review" else tick._FIXER_CONFIG
    if record == "terminal":
        wt, marker, intent, attempts = pending_terminal_decision(root, owner, "cap", env["LOOP_TEST_SHA"])
        original = intent.read_bytes()
    else:
        wt = root / "pr-12"
        wt.mkdir()
        marker = ordinary_marker(owner, env["LOOP_TEST_SHA"], lease=True)
        (wt / "dispatch.json").write_text(json.dumps(marker))
    result = run_tick(repo, env, "--only", scope)
    assert result.returncode == 0, result.stderr
    assert items(repo) == before and not (repo / "unexpected").exists()
    assert json.loads((wt / "dispatch.json").read_text()) == marker
    if record == "terminal":
        assert intent.read_bytes() == original and attempts.read(12) == 1
    assert not [c for c in calls(repo) if c[1:3] in (["pr", "edit"], ["pr", "comment"])]
    cadence, = [line for line in result.stderr.splitlines() if line.startswith("tick-cadence:")]
    assert "stop=true" in cadence and "--only list settled" in cadence, result.stderr
    assert "PR #12" in result.stderr and "conflicting workflow labels" in result.stderr
    assert "comment history conflict" not in result.stderr
    assert sum(e["action"] == "workflow_conflict" for e in log_entries(repo)) == 1


def test_expansion_failure_harvests_but_starts_no_engine(only_repo):
    repo, env = only_repo
    write_items(repo, {"issue:3": ["ai:available"], "issue:5": ["ai:available"]})
    first = run_tick(repo, env, "--only", "#3")
    assert first.returncode == 0, first.stderr
    marker_3 = repo / ".claude/worktrees/issue-3/dispatch.json"
    wait_for_file(repo / "engine-started")
    (repo / "engine-exit").touch()
    wait_for_engine_exit(json.loads(marker_3.read_text())["pid"])
    env["LOOP_TEST_FAIL_CLOSING_REFS"] = "1"

    second = run_tick(repo, env, "--only", "#5")

    assert second.returncode == 2, second.stderr
    state = items(repo)
    assert state["issue:3"] == ["ai:needs-human-decision"], "harvest must still run"
    assert not marker_3.exists()
    assert state["issue:5"] == ["ai:available"], "no engine may start"
    assert not (repo / ".claude/worktrees/issue-5").exists()
    assert "PARTIAL (dispatch skipped: --only scope unreadable)" in second.stderr
    cadence = [line for line in second.stderr.splitlines() if line.startswith("tick-cadence:")]
    assert len(cadence) == 1 and "stop=false" in cadence[0] and "state unknown" in cadence[0]
    assert any(entry["action"] == "only_scope_unreadable" for entry in log_entries(repo))

    # The next tick reads the list again and, with the read restored, launches it.
    del env["LOOP_TEST_FAIL_CLOSING_REFS"]
    third = run_tick(repo, env, "--only", "#5")
    assert third.returncode == 0, third.stderr
    assert items(repo)["issue:5"] == ["ai:implementing"]


def test_history_conflict_drains_mixed_list_and_reports_once(loop_repo):
    repo, env = loop_repo
    env["LOOP_TEST_STAGE"] = "implement"
    (repo / "label").write_text("ai:available")
    pr = dict(scope_item(8, "ai:revised"), baseRefName="main", headRefOid=env["LOOP_TEST_SHA"],
              headRepository={"nameWithOwner": "example/loop"}, isCrossRepository=False)
    (repo / "target-items.json").write_text(json.dumps({"pr:8": pr}))
    url = "https://github.com/example/loop/pull/8#issuecomment-99"
    note = dict(id="C", url=url, body="Edited", author={"login": "test-owner"},
                createdAt="2026-01-01T00:00:00Z", updatedAt="2026-01-02T00:00:00Z",
                editor={"login": "test-owner"}, lastEditedAt="2026-01-02T00:00:00Z",
                includesCreatedEdit=True)
    context = {"pr_number": 8, "pr": {"body": "PR", "closingIssuesReferences": []}, "issues": {},
               "discussion": {"PR": {"comments": [[note]]}, "C": {"userContentEdits": [[]]}}}
    path = repo / "context.json"
    path.write_text(json.dumps(context))
    cursor = mark(repo, env)
    stderr = repo / "loop.stderr"
    with stderr.open("w") as err:
        proc = subprocess.Popen(["bash", TICK_SH, "--loop", "--only", "pr:8,#7"],
                                cwd=repo, env=env, stdout=err, stderr=err)
        try:
            wait_for(lambda: cadence_lines(stderr) and (repo / "engine-started").exists(),
                     proc, stderr, 90)
            assert "stop=false" in cadence_lines(stderr)[0]
            (repo / "engine-exit").touch()
            wait_for(lambda: len(cadence_lines(stderr)) >= 2, proc, stderr, 90)
            assert "stop=true" in cadence_lines(stderr)[-1], stderr.read_text()
            assert proc.wait(timeout=20) == 0
        finally:
            (repo / "engine-exit").touch()
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=20)
    assert (repo / "label").read_text() == "ai:needs-human-decision"
    assert not list((repo / ".claude/worktrees").glob("*/dispatch.json"))
    watch = subprocess.check_output(["bash", EVENTS_SH, "--follow", "--milestones", "--cursor", cursor],
                                    cwd=repo, env=env, text=True, timeout=30)
    status = subprocess.check_output(["bash", Path(EVENTS_SH).with_name("status.sh")],
                                     cwd=repo, env=env, text=True, timeout=30)
    for output in (stderr.read_text(), watch, status):
        assert output.count(url) == 1, output
        assert "missing edit history" in output and "reconcile-comment pr:8" in output
        assert "--original-file PATH" in output
    # A previous conflict cannot turn a later GitHub failure into a stop.
    context["discussion"]["C"]["userContentEdits"] = ["read-failure"]
    path.write_text(json.dumps(context))
    retry = run_tick(repo, env, "--only", "pr:8")
    assert "stop=false" in retry.stderr and "state unknown" in retry.stderr
    assert url not in retry.stderr


def test_native_loop_stops_on_first_tick_when_listed_items_settle(only_repo):
    # Default quiet streak (3): a settled list must not wait for heartbeats.
    repo, env = only_repo
    write_items(repo, {
        "issue:5": ["ai:ready-for-human"],
        "pr:7": ["ai:needs-human-decision"],
        "issue:6": ["ai:available"],
    })

    result = subprocess.run(["bash", TICK_SH, "--loop", "--only", "#5,pr:7"], cwd=repo,
                            env=env, capture_output=True, text=True, timeout=120)

    assert result.returncode == 0, result.stderr
    cadence = [line for line in result.stderr.splitlines() if line.startswith("tick-cadence:")]
    assert len(cadence) == 1 and "stop=true" in cadence[0], result.stderr
    reason = cadence[0].split('reason="', 1)[1][:-1]
    assert "--only list settled" in reason, reason
    assert "issue #5 ai:ready-for-human" in reason and "pr #7 ai:needs-human-decision" in reason
    assert f"tick: {reason}" in result.stderr
    assert any(entry["action"] == "loop_only_stop" and entry["reason"] == reason
               for entry in log_entries(repo))
    assert items(repo)["issue:6"] == ["ai:available"]


def test_milestone_watch_armed_after_the_loop_stopped_still_reports_the_stop(only_repo):
    repo, env = only_repo
    write_items(repo, {"issue:5": ["ai:ready-for-human"]})
    run_tick(repo, env, "--only", "#5")  # Retained history the watch must skip.
    # Documented order: mark, start the loop, arm the watch. This loop settles
    # and exits on its first tick, before the watch starts.
    cursor = mark(repo, env)
    loop = subprocess.run(["bash", TICK_SH, "--loop", "--only", "#5"], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=120)
    assert loop.returncode == 0, loop.stderr

    watch = subprocess.run(["bash", EVENTS_SH, "--follow", "--milestones", "--cursor", cursor],
                           cwd=repo, env=env, capture_output=True, text=True, timeout=30)

    assert watch.returncode == 0, watch.stderr
    lines = watch.stdout.splitlines()
    assert len(lines) == 1, lines
    assert "loop stopped: --only #5: issue #5 ai:ready-for-human; --only list settled" in lines[0]


def test_milestone_watch_armed_after_launch_reports_the_whole_run(only_repo):
    repo, env = only_repo
    write_items(repo, {"issue:5": ["ai:available"]})
    cursor = mark(repo, env)
    loop = subprocess.Popen(["bash", TICK_SH, "--loop", "--only", "#5"], cwd=repo, env=env,
                            text=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    watch = None
    try:
        wait_for_file(repo / "engine-started")  # The launch precedes the watch.
        watch = subprocess.Popen(["bash", EVENTS_SH, "--follow", "--milestones", "--cursor",
                                  cursor, "--json"], cwd=repo, env=env, text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert json.loads(watch.stdout.readline())["event"] == "launch"
        (repo / "engine-exit").touch()
        stdout, stderr = watch.communicate(timeout=120)
        _, loop_stderr = loop.communicate(timeout=120)
    finally:
        for proc in (watch, loop):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()

    assert loop.returncode == 0, loop_stderr
    assert watch.returncode == 0, stderr
    events = [json.loads(line) for line in stdout.splitlines()]
    assert [(e["event"], e["number"]) for e in events] == [("terminal", 5), ("stopped", None)]
    assert events[0]["details"]["label"] == "ai:needs-human-decision"
    assert "--only list settled" in events[1]["message"]


def test_native_loop_stops_with_list_exhaustion_when_drained(only_repo):
    repo, env = only_repo
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write("loop_quiescent_stop_after=1\n")
    # No ai: label and no closing PR: not dispatchable, but not settled either.
    write_items(repo, {
        "issue:5": [],
        "issue:6": ["ai:available"],
    })

    result = subprocess.run(["bash", TICK_SH, "--loop", "--only", "#5"], cwd=repo, env=env,
                            capture_output=True, text=True, timeout=120)

    assert result.returncode == 0, result.stderr
    cadence = [line for line in result.stderr.splitlines() if line.startswith("tick-cadence:")]
    assert len(cadence) == 1 and "stop=true" in cadence[0], result.stderr
    reason = cadence[0].split('reason="', 1)[1][:-1]
    assert "--only list exhausted" in reason and "issue #5 no ai: label" in reason
    assert f"tick: {reason}" in result.stderr
    assert any(entry["action"] == "loop_only_stop" and entry["reason"] == reason
               for entry in log_entries(repo))
    # Unlisted work stays queued and untouched; the full-queue counter is not used.
    assert items(repo)["issue:6"] == ["ai:available"]
    counters = repo / ".claude/worktrees/.tick-state/quiescent-counters"
    assert not (counters / "queue.txt").exists()
    assert [path.name.startswith("only-") for path in counters.iterdir()] == [True]


def test_drained_list_stays_warm_while_unlisted_local_engine_runs(only_repo):
    repo, env = only_repo
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write("loop_quiescent_stop_after=1\n")
    write_items(repo, {"issue:3": ["ai:available"], "issue:5": ["ai:ready-for-human"]})
    first = run_tick(repo, env, "--only", "#3")
    assert first.returncode == 0, first.stderr
    wait_for_file(repo / "engine-started")

    second = run_tick(repo, env, "--only", "#5")

    assert second.returncode == 0, second.stderr
    cadence = [line for line in second.stderr.splitlines() if line.startswith("tick-cadence:")]
    assert len(cadence) == 1, second.stderr
    assert "stop=false" in cadence[0] and "1 in-flight" in cadence[0], cadence[0]
    assert (repo / ".claude/worktrees/issue-3/dispatch.json").exists()


def test_cli_rejects_invalid_scope_before_any_github_call(only_repo):
    repo, env = only_repo
    write_items(repo, {"issue:5": ["ai:available"]})
    for argv in (["--only", "#5,"], ["--only", "#5", "pr:7"], ["--loop", "#5", "pr:7"]):
        result = run_tick(repo, env, *argv)
        assert result.returncode == 1, result.stderr
    assert not (repo / "calls.jsonl").exists()



def test_listed_prs_beyond_the_queue_page_reach_review_and_fix_gates(only_repo):
    repo, env = only_repo
    # Two full 200-item pages of unlisted PRs. The shim honors --limit and
    # lists in key order, so pr:7 and pr:8 fall beyond both pages.
    state = {f"pr:{n}": ["ai:implemented"] for n in range(1000, 1200)}
    state.update({f"pr:{n}": ["ai:changes-requested"] for n in range(2000, 2200)})
    # A hold makes each listed PR stop at its eligibility gate, which proves
    # the stage considered it without launching an engine.
    state["pr:7"] = ["ai:implemented", "ai:needs-human-decision"]
    state["pr:8"] = ["ai:changes-requested", "ai:needs-human-decision"]
    write_items(repo, state)

    result = run_tick(repo, env, "--only", "pr:7,pr:8")

    assert result.returncode == 0, result.stderr
    assert not (repo / "unexpected").exists(), (repo / "unexpected").read_text()
    gated = {(entry["stage"], entry["pr"]) for entry in log_entries(repo)
             if entry["action"] == "skip" and entry["reason"] == "human hold label present"}
    assert ("review", 7) in gated and ("fix", 8) in gated, gated
    tick_calls = calls(repo)
    pickup = {"ai:implemented", "ai:revised", "ai:changes-requested"}
    assert not [call for call in tick_calls if call[1:3] == ["pr", "list"]
                and pickup & set(call)], "a list tick must not page a pickup queue"
    assert not [call for call in tick_calls if call[1:3] == ["pr", "view"]
                and int(call[3]) >= 1000], "an unlisted PR must receive no read"
    assert not [call for call in tick_calls if call[2:3] in (["edit"], ["comment"])]
    assert items(repo) == state


def test_full_queue_tick_never_launches_a_planning_or_wrong_type_item(only_repo):
    """An interrupted approval or a stray label never starts an engine.

    ``ai:planned`` beside ``ai:available`` is an approval that stopped halfway;
    the other two items carry a stage label that their type cannot carry or a
    planning label on a PR. The tick launches only the plain control issue and
    writes no label on any refused item.
    """
    repo, env = only_repo
    refused = {
        "issue:5": ["ai:planned", "ai:available"],
        "issue:6": ["ai:available", "ai:ready-for-human"],
        "pr:7": ["ai:revised", "ai:planned"],
        "pr:9": ["ai:revised", "ai:available"],
    }
    write_items(repo, {**refused, "issue:8": ["ai:available"]})

    result = run_tick(repo, env)

    assert result.returncode == 0, result.stderr
    assert not (repo / "unexpected").exists(), (repo / "unexpected").read_text()
    state = items(repo)
    assert {key: state[key] for key in refused} == refused
    assert state["issue:8"] == ["ai:implementing"]
    markers = sorted(path.parent.name for path in
                     (repo / ".claude/worktrees").glob("*/dispatch.json"))
    assert markers == ["issue-8"]
    edits = [call for call in calls(repo) if call[2:3] in (["edit"], ["comment"])]
    assert [call[1:4] for call in edits] == [["issue", "edit", "8"]]
    skips = {(entry["stage"], entry["pr"]): entry for entry in log_entries(repo)
             if entry["phase"] == "dispatch" and entry["action"] == "skip"}
    assert "planning label" in skips[("implement", 5)]["reason"]
    assert skips[("implement", 5)]["details"]["blocking_labels"] == ["ai:planned"]
    assert "cannot carry" in skips[("implement", 6)]["reason"]
    assert "planning label" in skips[("review", 7)]["reason"]
    assert "cannot carry" in skips[("review", 9)]["reason"]


@pytest.mark.parametrize("argv", [("--only", "#5"), ("#5",)])
def test_scoped_tick_never_launches_an_interrupted_approval(only_repo, argv):
    """``--only`` and a positional target apply the same pickup rule."""
    repo, env = only_repo
    state = {"issue:5": ["ai:planned", "ai:available"]}
    write_items(repo, state)

    result = run_tick(repo, env, *argv)

    assert result.returncode == 0, result.stderr
    assert not (repo / "unexpected").exists(), (repo / "unexpected").read_text()
    assert items(repo) == state
    assert not list((repo / ".claude/worktrees").glob("*/dispatch.json"))
    assert not [call for call in calls(repo) if call[2:3] in (["edit"], ["comment"])]
    assert any(entry["action"] == "skip" and entry["pr"] == 5
               and "planning label" in entry["reason"]
               for entry in log_entries(repo))


def test_startup_failure_banner_names_the_requested_list(only_repo):
    repo, env = only_repo
    Path(env["PR_PIPELINE_CONFIG"]).write_text('[operator]\nlogin="test-owner"\n')
    write_items(repo, {"issue:5": ["ai:available"]})

    result = run_tick(repo, env, "--only", "#5,pr:7")

    assert result.returncode == 6, result.stderr
    banner = subprocess.run(
        [sys.executable, str(Path(pipeline.__file__)), "dispatch-scope",
         "--log-dir", str(repo / ".claude/worktrees/.tick-log")],
        capture_output=True, text=True, check=True,
    ).stdout
    assert banner.startswith(
        "--only #5,pr:7 (requested; scope not resolved; no engine started)"
    ), banner
    assert "full queue" not in banner


# --- Helpers ---


@contextmanager
def native_loop(repo, env, launcher, clients=()):
    stderr = repo / "loop.stderr"
    with stderr.open("w") as log:
        loop = subprocess.Popen([launcher, "tick", "--loop", "--only", "#5", "--impl-model", "sonnet"],
                                cwd=repo, env=env, stdout=log, stderr=log)
    try:
        yield loop, stderr
    finally:
        (repo / "pause-startup").unlink(missing_ok=True)
        (repo / "engine-exit").touch()
        for proc in (loop, *clients):
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def install_launcher(repo, env):
    install = Path(__file__).resolve().parents[3]
    env["PR_PIPELINE_HOME"] = str(install)
    subprocess.run(["bash", install / "skills/tick/install-launcher.sh"],
                   cwd=repo, env=env, check=True, capture_output=True)
    return Path(env["HOME"]) / ".claude/pr-pipeline/bin/pr-pipeline"


def enqueue(repo, env, launcher, *args):
    return subprocess.run([launcher, "enqueue", *args], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=45)


def mark(repo, env):
    result = subprocess.run(["bash", EVENTS_SH, "--mark"], cwd=repo, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def run_tick(repo, env, *argv):
    return subprocess.run(["bash", TICK_SH, *argv], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=120)


def write_items(repo, labels):
    (repo / "items.json").write_text(json.dumps(labels))


def items(repo):
    return json.loads((repo / "items.json").read_text())


def calls(repo):
    path = repo / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def log_entries(repo):
    return [json.loads(line) for log in (repo / ".claude/worktrees/.tick-log").glob("*.jsonl")
            for line in log.read_text().splitlines()]


def wait_for_file(path, timeout=60):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.05)
    pytest.fail(f"{path} did not appear")


def wait_for_engine_exit(pid, timeout=60):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if group_gone(pid):
            return
        time.sleep(0.05)
    pytest.fail(f"engine {pid} did not exit")


GH_SHIM = PICKUP_SHIM + '''
import json, os, sys
from pathlib import Path
root = Path(os.environ["LOOP_TEST_ROOT"])
a = sys.argv[1:]
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps(["gh", *a]) + "\\n")
state_path = root / "items.json"
state = json.loads(state_path.read_text())
goal_path = root / "goals.json"
goals = json.loads(goal_path.read_text()) if goal_path.exists() else {}

def item(kind, number):
    labels = state.get(f"{kind}:{number}")
    if labels is None:
        (root / "unexpected").write_text(repr(a))
        raise AssertionError(a)
    return {"number": number, "title": f"Fixture {number}", "body": "Fixture contract",
            "state": "OPEN", "author": {"login": "test-owner"}, "isCrossRepository": False,
            "headRepository": {"name": "loop", "nameWithOwner": "example/loop"},
            "labels": [{"name": name} for name in labels],
            "closedByPullRequestsReferences": [], "closingIssuesReferences": []}

result = None
if a == ["--version"]:
    print("gh version 2.75.0"); sys.exit(0)
elif a[0] == "api" and "/labels?" in a[1]:
    if (root / "pause-startup").exists():
        import time
        (root / "paused").touch()
        while (root / "pause-startup").exists():
            time.sleep(0.02)
    result = [[{"name": name} for name in json.loads(os.environ["LOOP_TEST_LABELS"])]]
elif a[:2] == ["api", "graphql"] and any("query AvailableIssues" in arg or "blockedBy(" in arg for arg in a):
    variables = dict(arg.split("=", 1) for arg in a if "=" in arg)
    assert a[2:4] == ["--hostname", "github.com"]
    assert variables["owner"] == "example" and variables["name"] == "loop"
    query = variables["query"]
    if "number" in variables:
        for field in ("issue(number: $number)", "blockedBy(", "stateReason", "totalBlockedBy",
                      "repository { nameWithOwner }", "LABELED_EVENT", "filteredCount",
                      "closedByPullRequestsReferences(", "subIssuesSummary { total }"):
            assert field in query
        path = root / "pickup.json"
        changes = json.loads(path.read_text()) if path.exists() else {}
        number = variables["number"]
        lease = root / ".claude/worktrees" / ("issue-" + number) / "dispatch.json"
        if lease.exists() and json.loads(lease.read_text()).get("state") == "launching":
            (root / "checked-lease").write_text(lease.read_text())
            number_key = "launch:" + number
        else:
            number_key = number
        result = issue_page(item("issue", int(number)), "example/loop",
                            changes.get(number_key, changes.get(number, "ready")))
    else:
        assert variables["login"] == "test-owner" and variables["label"] == "ai:available"
        assert "createdBy: $login" in query and "states: [OPEN]" in query and "labels: [$label]" in query
        available = [item("issue", int(key.split(":")[1])) for key, labels in state.items()
                     if key.startswith("issue:") and "ai:available" in labels]
        result = available_page(available, variables.get("cursor", 0))
elif a[:2] == ["api", "graphql"] and any("subIssues(" in arg for arg in a):
    variables = dict(arg.split("=", 1) for arg in a if "=" in arg)
    assert a[2:4] == ["--hostname", "github.com"]
    assert variables["owner"] == "example" and variables["name"] == "loop"
    query = variables["query"]
    assert "labels(first: 100)" in query and "subIssuesSummary { total }" in query
    if "number" in variables:
        assert "issue(number: $number)" in query and "totalCount" in query
        issue = goals[variables["number"]]
        issue.update(issue.get("onRead", {}))
        comments = issue["comments"]
        selected = {"totalCount": comments["totalCount"]}
        if "comments(last: 1)" in query:
            selected["nodes"] = comments["nodes"][-1:]
        else:
            assert "comments(first: 1)" in query
        payload = {"issue": {**issue, "comments": selected}}
    else:
        if os.environ.get("FAIL_GOAL") == "scan":
            sys.exit(1)
        assert variables["login"] == "test-owner"
        assert "createdBy: $login" in query and "states: [OPEN]" in query
        nodes = [g for g in goals.values() if g["state"] == "OPEN"]
        start = int(variables.get("cursor", 0))
        payload = {"issues": {"nodes": nodes[start:start+100], "totalCount": len(nodes),
                              "pageInfo": {"hasNextPage": start+100 < len(nodes),
                                           "endCursor": str(start+100)}}}
    result = {"data": {"repository": payload}}
    if "receipt" in variables:
        assert "node(id: $receipt)" in query and "... on IssueComment" in query
        result["data"]["node"] = next((c for c in comments["nodes"]
                                       if c["id"] == variables["receipt"]), None)
elif a[:2] == ["api", "graphql"] and any("updateIssueComment(" in arg for arg in a):
    variables = dict(arg.split("=", 1) for arg in a if "=" in arg)
    assert a[2:4] == ["--hostname", "github.com"]
    assert "updateIssueComment(input: {id: $id, body: $body})" in variables["query"]
    [(issue, comment)] = [(g, c) for g in goals.values() for c in g["comments"]["nodes"]
                          if c["id"] == variables["id"]]
    assert comment["viewerDidAuthor"] is True
    if os.environ.get("FAIL_GOAL") == "edit":
        sys.exit(1)
    comment["body"] = variables["body"]
    issue.update(issue.get("afterEdit", {}))
    goal_path.write_text(json.dumps(goals))
    if os.environ.get("FAIL_GOAL") == "edit-response":
        sys.exit(1)
    result = {"data": {"updateIssueComment": {"issueComment": comment}}}
elif a[:2] == ["api", "graphql"] and any("viewerDidAuthor" in arg for arg in a):
    issue = next(g for g in goals.values() if "id=" + g["id"] in a)
    result = {"data": {"node": {"comments": issue["comments"]}}}
elif a[:2] in (["issue", "comment"], ["issue", "close"]) and a[2] in goals:
    issue = goals[a[2]]
    if a[1] == "comment":
        comments = issue["comments"]
        comments["totalCount"] += 1
        comments["pageInfo"]["endCursor"] = "end"
        comments["nodes"].append({"id": f"IC_{a[2]}_{comments['totalCount']}",
                                  "viewerDidAuthor": True, "body": a[a.index("--body") + 1]})
        issue.update(issue.get("afterComment", {}))
    else:
        if os.environ.get("FAIL_GOAL") == "close":
            sys.exit(1)
        issue["state"] = "CLOSED"
    goal_path.write_text(json.dumps(goals))
    if os.environ.get("FAIL_GOAL") == "comment-response":
        sys.exit(1)
    sys.exit(0)
elif a[:2] in (["issue", "list"], ["pr", "list"]):
    label = a[a.index("--label") + 1]
    result = [item(a[0], int(key.split(":")[1])) for key, labels in sorted(state.items())
              if key.startswith(a[0] + ":") and label in labels]
    if "--limit" in a:
        result = result[:int(a[a.index("--limit") + 1])]
elif a[:2] in (["issue", "view"], ["pr", "view"]):
    if os.environ.get("LOOP_TEST_FAIL_CLOSING_REFS") and "closedByPullRequestsReferences" in a:
        print("GraphQL: rate limited", file=sys.stderr); sys.exit(1)
    result = item(a[0], int(a[2]))
    if a[0] == "issue" and a[3:5] == ["--json", "body"]:
        failure = root / f"fail-body-once-{a[2]}"
        if failure.exists():
            failure.unlink()
            print("issue body unavailable", file=sys.stderr)
            sys.exit(1)
        result["body"] = os.environ.get("LOOP_TEST_ISSUE_BODY", result["body"])
elif a[:2] in (["issue", "edit"], ["pr", "edit"]):
    key = f"{a[0]}:{a[2]}"
    labels = state[key]
    if "--remove-label" in a:
        labels = [name for name in labels if name != a[a.index("--remove-label") + 1]]
    added = a[a.index("--add-label") + 1]
    if added not in labels:
        labels.append(added)
    state[key] = labels
    state_path.write_text(json.dumps(state))
    sys.exit(0)
elif a[:2] in (["issue", "comment"], ["pr", "comment"]):
    print("https://example.invalid/comment/1"); sys.exit(0)
elif a[:2] == ["api", "graphql"] and any("LABELED_EVENT" in value for value in a):
    number = int(a[-1].split("=", 1)[1])
    actors = json.loads((root / "actors.json").read_text()) if (root / "actors.json").exists() else {}
    result = pickup_pages(number, state["pr:%d" % number], actors.get("pr:%d" % number, "test-owner"))
elif a[:2] == ["api", "graphql"] and "--slurp" in a:
    # Held PRs read their comment history to decide a resume; none is present.
    result = [{"data": {"repository": {"pullRequest": {"reviews": {"totalCount": 0, "nodes": [],
            "pageInfo": {"hasNextPage": False, "endCursor": None}}, "comments": {
        "totalCount": 0, "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}]
else:
    (root / "unexpected").write_text(repr(a))
    raise AssertionError(a)
if "-q" in a:
    query = a[a.index("-q") + 1]
    if query == ".[].number":
        print("\\n".join(str(x["number"]) for x in result))
    elif query == ".labels[].name":
        print("\\n".join(x["name"] for x in result["labels"]))
    elif query.startswith(".") and query[1:] in result:
        print(result[query[1:]])
    else:
        (root / "unexpected").write_text(query)
        raise AssertionError(query)
else:
    print(json.dumps(result))
'''
