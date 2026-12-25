"""Issue admission, launch and cadence against the operator's #171 evidence."""

from __future__ import annotations

import json
import os
import signal
import subprocess
from pathlib import Path
from unittest import mock

import pytest

import pipeline
import tick
from conftest import TRUSTED_AUTHOR, available_page, issue_page
from test_only_smoke import (
    TICK_SH, calls, items, log_entries, only_repo, run_tick, wait_for_file, write_items,
)
from test_smoke_loop import ENGINE_SHIM, cadence_lines, run_until_reported_stop, wait_for, write_peer


@pytest.fixture
def recordings():
    return json.loads((Path(__file__).parent / "fixtures/blocked_by.json").read_text())["responses"]


@pytest.fixture
def candidate():
    return {"number": 6, "state": "OPEN", "author": {"login": TRUSTED_AUTHOR},
            "labels": [{"name": "ai:available"}]}


@pytest.fixture
def issue_lease(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "WT_ROOT", str(tmp_path))
    work = tmp_path / "issue-6"
    work.mkdir()
    dispatch = {
        "pr_number": 6, "stage": "implement", "dispatch_id": "impl-6-publish-first",
        "engine": "claude", "deadline": 123, "pre_label": "ai:available",
        "base_ref": "main", "base_sha": "a" * 40, "head_sha": "a" * 40,
        "publication": {"repo": "example/loop", "remote": "origin",
                        "branch": "agent/issue-6", "tree": "a" * 40},
    }
    (work / "dispatch.json").write_text(json.dumps(dict(dispatch, state="launching")))
    path = tmp_path / ".tick-state/publication/implement-6.json"
    path.parent.mkdir(parents=True)
    return work, path, {"dispatch": dispatch, "candidate": "", "status": "checking"}


@pytest.mark.parametrize("names, expected", [
    (["open"], "waiting"),
    (["closed"], "ready"),  # COMPLETED, NOT_PLANNED and DUPLICATE
    (["page1", "page2", "page3"], "waiting"),
    (["page1"], "unknown"),
    (["hidden"], "unresolvable"),
    (["mixed_hidden"], "unresolvable"),
    (["visible"], "waiting"),
    (["mixed_visible"], "waiting"),
    ([], "unknown"),
])
def test_recorded_blockers(recordings, names, expected):
    assert pipeline.dependency_verdict([recordings[name] for name in names]) == expected


def test_distinct_repository_and_number_must_match_both_totals(recordings):
    page = recordings["closed"]
    issue = page["data"]["repository"]["issue"]
    nodes = issue["blockedBy"]["nodes"]
    nodes[0]["number"] = nodes[1]["number"]
    assert pipeline.dependency_verdict([page]) == "unresolvable"
    nodes[0]["repository"]["nameWithOwner"] = "other/project"
    assert pipeline.dependency_verdict([page]) == "ready"
    nodes.pop()
    assert pipeline.dependency_verdict([page]) == "unresolvable"
    issue["issueDependenciesSummary"]["totalBlockedBy"] = 2
    assert pipeline.dependency_verdict([page]) == "unresolvable"


def test_unreadable_blocker_outranks_open_but_failure_outranks_both(recordings):
    page = recordings["mixed_visible"]
    nodes = page["data"]["repository"]["issue"]["blockedBy"]["nodes"]
    nodes[1] = None
    assert pipeline.dependency_verdict([page]) == "unresolvable"
    nodes[0]["state"] = "unknown"
    assert pipeline.dependency_verdict([page]) == "unknown"


@pytest.mark.parametrize("error,field,expected", [
    ("FORBIDDEN", "blockedBy", "unresolvable"),
    ("NOT_FOUND", "blockedBy", "unresolvable"),
    ("RATE_LIMITED", "blockedBy", "unknown"),
    ("FORBIDDEN", "labels", "unknown"),
])
def test_only_access_errors_on_a_blocker_are_conclusive(recordings, error, field, expected):
    page = recordings["closed"]
    page["errors"] = [{"type": error, "path": ["repository", "issue", field, "nodes", 0]}]
    assert pipeline.dependency_verdict([page]) == expected


@pytest.mark.parametrize("change,expected", [
    ("ready", True), ("waiting", False), ("hidden", False), ("goal", False),
    ("closing", False), ("foreign", False), ("missing", False), ("bot", False),
    ("ai:needs-human-decision", False), ("ai:planned", False), ("closed", False),
    ("failure", None), ("bad event", None), ("wrong repository", None),
])
def test_dispatch_and_every_cadence_path_agree(monkeypatch, candidate, change, expected):
    def read(*args):
        if "closedByPullRequestsReferences" in args:
            return {"closedByPullRequestsReferences": []}
        if args[:2] == ("issue", "view"):
            return candidate
        if args[:2] == ("pr", "list"):
            return []
        if any("query AvailableIssues" in arg for arg in args):
            return available_page([candidate])
        assert args[:2] == ("api", "graphql")
        if change == "failure":
            raise OSError("gh unavailable")
        page = issue_page(candidate, tick.TRUSTED_HEAD_REPO, change)
        issue = page["data"]["repository"]["issue"]
        if change == "bad event":
            issue["timelineItems"]["nodes"][0]["createdAt"] = None
        if change == "wrong repository":
            issue["repository"]["nameWithOwner"] = "elsewhere/repo"
        return page

    monkeypatch.setattr(tick, "gh_json", read)
    monkeypatch.setattr(tick, "gh_text", lambda *args: "ai:available")
    monkeypatch.setattr(tick, "can_dispatch_now", lambda **kwargs: mock.Mock(can_dispatch=True))
    launch = mock.Mock()
    monkeypatch.setattr(tick, "_dispatch_one_implementer", launch)
    tick.dispatch_implementers(authoritative_in_flight=[])
    assert launch.called is (expected is True)
    target = ("issue", 6)
    assert tick._target_actionable_state(target) is expected
    assert tick._observe_only_state(tick.OnlyScope((target,), (target,))).actionable is expected
    assert tick._compute_post_dispatch_state()[1] is expected
    assert tick._has_actionable_queue() is (expected is not False)


def test_issue_queue_follows_a_valid_cursor_even_after_a_short_page(monkeypatch, candidate):
    older = dict(candidate, number=5)
    first, last = available_page([candidate]), available_page([older])
    first["data"]["repository"]["issues"].update(
        totalCount=2, pageInfo={"hasNextPage": True, "endCursor": "older"},
    )
    last["data"]["repository"]["issues"]["totalCount"] = 2
    read = mock.Mock(side_effect=[first, last])
    monkeypatch.setattr(tick, "gh_json", read)
    assert tick._available_issues() == [candidate, older]
    assert "cursor=older" in read.call_args.args


def test_partial_queue_does_not_dispatch_or_establish_quiescence(monkeypatch, candidate):
    def read(*args):
        if args[:2] == ("pr", "list"):
            return []
        if "cursor=100" in args:
            raise subprocess.CalledProcessError(1, args)
        return available_page([dict(candidate, number=n) for n in range(1, 102)])

    monkeypatch.setattr(tick, "gh_json", read)
    launch = mock.Mock()
    monkeypatch.setattr(tick, "_dispatch_one_implementer", launch)
    tick.dispatch_implementers(authoritative_in_flight=[])
    launch.assert_not_called()
    assert tick._compute_post_dispatch_state()[1] is None
    assert tick._has_actionable_queue()


def test_independent_blocker_and_label_cursors(monkeypatch, candidate, recordings):
    candidate["number"] = 8
    reads = []

    def read(*args):
        v = dict(a.split("=", 1) for a in args if "=" in a)
        reads.append((v.get("blockers"), v.get("events")))
        page = issue_page(candidate, tick.TRUSTED_HEAD_REPO)
        issue = page["data"]["repository"]["issue"]
        issue.update(recordings["page" + str(len(reads))]["data"]["repository"]["issue"])
        timeline = issue["timelineItems"]
        if len(reads) == 1:
            timeline["filteredCount"] = 2
            timeline["pageInfo"] = {"hasNextPage": True, "endCursor": "more"}
        else:
            timeline["nodes"][0].update(id="later", actor={"__typename": "User", "login": "foreign"})
        return page

    monkeypatch.setattr(tick, "gh_json", read)
    pickup = tick._issue_pickup(8)
    assert not pickup.admitted and "another login" in pickup.reason
    assert reads == [(None, None), ("Mg", "more"), ("NA", "more")]


def test_late_label_event_cannot_reuse_stale_blocker_summary(monkeypatch, candidate):
    first = issue_page(candidate, tick.TRUSTED_HEAD_REPO)
    later = issue_page(candidate, tick.TRUSTED_HEAD_REPO, "hidden")
    timeline = first["data"]["repository"]["issue"]["timelineItems"]
    timeline.update(filteredCount=2, pageInfo={"hasNextPage": True, "endCursor": "next"})
    later["data"]["repository"]["issue"]["timelineItems"]["nodes"][0]["id"] = "LE_2"
    read = mock.Mock(side_effect=[first, later])
    monkeypatch.setattr(tick, "gh_json", read)
    with pytest.raises(ValueError, match="dependency summary changed"):
        tick._issue_pickup(6)
    assert "events=next" in read.call_args.args


@pytest.mark.parametrize("damage", ["duplicate", "count", "identity", "cursor", "missing time"])
def test_malformed_evidence_stays_unknown(monkeypatch, candidate, damage):
    page = issue_page(candidate, tick.TRUSTED_HEAD_REPO)
    issue = page["data"]["repository"]["issue"]
    events = issue["timelineItems"]
    if damage == "duplicate":
        events["nodes"] *= 2
        events["filteredCount"] = 2
    elif damage == "count":
        issue["subIssuesSummary"]["total"] = False
    elif damage == "identity":
        issue["number"] += 1
    elif damage == "cursor":
        events["pageInfo"] = {"hasNextPage": True, "endCursor": "again"}
    else:
        issue["issueDependenciesSummary"]["totalBlockedBy"] = 1
        del events["nodes"][0]["createdAt"]
    read = mock.Mock(return_value=page)
    monkeypatch.setattr(tick, "gh_json", read)
    with pytest.raises(ValueError):
        tick._issue_pickup(6)
    assert read.call_count <= 2


def test_blocker_field_error_is_conclusive_even_when_gh_exits_nonzero(monkeypatch, candidate):
    page = issue_page(candidate, tick.TRUSTED_HEAD_REPO, "waiting")
    page["errors"] = [{"type": "FORBIDDEN", "path": [
        "repository", "issue", "blockedBy", "nodes", 0, "repository",
    ]}]
    page["data"]["repository"]["issue"]["blockedBy"]["nodes"][0]["repository"] = None
    failure = subprocess.CalledProcessError(1, ["gh"], output=json.dumps(page))
    monkeypatch.setattr(tick, "gh_json", mock.Mock(side_effect=failure))
    assert "unresolvable" in tick._issue_pickup(6).reason


def test_lease_refusal_does_not_claim_a_slot(monkeypatch, candidate):
    monkeypatch.setattr(tick, "gh_json", lambda *args: available_page([candidate]))
    monkeypatch.setattr(tick, "gh_text", lambda *args: "body")
    monkeypatch.setattr(tick, "_issue_pickup", lambda n: tick.Pickup(True))
    monkeypatch.setattr(tick, "can_dispatch_now", lambda **kwargs: mock.Mock(can_dispatch=True))
    refused = mock.Mock(return_value=False)
    monkeypatch.setattr(tick, "_dispatch_one_implementer", refused)
    occupied = []
    tick.dispatch_implementers(authoritative_in_flight=occupied)
    refused.assert_called_once()
    assert occupied == []


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize("change", [
    "waiting", "hidden", "ai:needs-human-decision", "ai:planned", "closed", "failed",
])
def test_refusal_after_lease_is_not_a_launch_failure(only_repo, change, engine):
    repo, env = only_repo
    write_peer(Path(env["PATH"].split(os.pathsep)[0]) / "codex", ENGINE_SHIM)
    env["LOOP_TEST_ENGINE"] = engine
    write_items(repo, {"issue:6": ["ai:available"]})
    before = "resolved" if change == "waiting" else "ready"
    (repo / "pickup.json").write_text(json.dumps({"6": before, "launch:6": change}))
    result = run_tick(repo, env, "--impl-engine", engine)
    assert result.returncode == 0, result.stderr
    assert json.loads((repo / "checked-lease").read_text())["engine"] == engine
    assert_no_launch(repo)
    entries = [e for e in log_entries(repo) if e["stage"] == "implement"]
    assert any(e["action"] == "launch_refused" and e["reason"] for e in entries)
    assert not any(e["action"] == "launch_failed" for e in entries)
    assert "issue-6" not in subprocess.check_output(
        ["git", "worktree", "list", "--porcelain"], cwd=repo, text=True,
    )


@pytest.mark.parametrize("engine,change", [("claude", "waiting"), ("codex", "failed")])
def test_refused_lease_survives_failed_removal_without_escalating(only_repo, tmp_path, engine, change):
    repo, env = only_repo
    write_peer(Path(env["PATH"].split(os.pathsep)[0]) / "codex", ENGINE_SHIM)
    env["LOOP_TEST_ENGINE"] = engine
    write_items(repo, {"issue:6": ["ai:available"]})
    pickup = repo / "pickup.json"
    pickup.write_text(json.dumps({"launch:6": change}))
    work = repo / ".claude/worktrees/issue-6"
    # Deny Git removal and unlink even when the test runner can bypass chmod.
    (tmp_path / "sitecustomize.py").write_text("""
import sys
from pathlib import Path

def deny_cleanup(event, args):
    if event == "subprocess.Popen" and args[1][:3] == ["git", "worktree", "remove"]:
        raise PermissionError("cannot remove worktree")
    if event == "os.remove" and Path(args[0]).name == "dispatch.json":
        raise PermissionError("cannot unlink lease")

sys.addaudithook(deny_cleanup)
""")
    denied = dict(env, PYTHONPATH=str(tmp_path))
    first = run_tick(repo, denied, "--impl-engine", engine)
    assert first.returncode == 0, first.stderr
    lease = json.loads((work / "dispatch.json").read_text())
    assert lease["engine"] == engine and lease["state"] == "launching"
    assert any(e["action"] == "launch_refused" for e in log_entries(repo))

    pickup.write_text('{"6": "waiting"}')
    # Age both copies of the lease so the controller binding remains exact.
    record = work.parent / ".tick-state/publication/implement-6.json"
    checking = json.loads(record.read_text())
    assert checking["status"] == "checking"
    lease["deadline"] = checking["dispatch"]["deadline"] = 123
    (work / "dispatch.json").write_text(json.dumps(lease))
    record.write_text(json.dumps(checking))
    attempts = work.parent / "issue-6-attempts"
    attempts.write_text("1")

    blocked = run_tick(repo, denied, "--impl-engine", engine)
    assert blocked.returncode == 0, blocked.stderr
    loop = running_loop(repo, denied, "--impl-engine", engine)
    assert json.loads((work / "dispatch.json").read_text()) == lease
    assert items(repo)["issue:6"] == ["ai:available"]
    assert attempts.read_text() == "1"
    failures = [e["phase"] for e in log_entries(repo)
                if e["action"] == "launch_cleanup_failed" and e["dispatch_id"] == lease["dispatch_id"]]
    assert sorted(failures) == ["dispatch", "harvest", "harvest"]
    for output in (blocked.stderr, loop):
        assert "1 in-flight" in output and "next_wake=270 stop=false" in output, output

    retry = run_tick(repo, env, "--impl-engine", engine)
    assert retry.returncode == 0, retry.stderr
    assert items(repo)["issue:6"] == ["ai:available"]
    assert attempts.read_text() == "1"
    assert_no_launch(repo)
    assert not work.exists()
    assert "issue-6" not in subprocess.check_output(
        ["git", "worktree", "list", "--porcelain"], cwd=repo, text=True,
    )


@pytest.mark.parametrize("admitted", [False, True])
def test_replaced_lease_during_final_read_blocks_cleanup_and_launch(tmp_path, monkeypatch, admitted):
    work = tmp_path / "issue-6"
    marker = work / "dispatch.json"
    monkeypatch.setattr(tick, "WT_ROOT", str(tmp_path))

    def git(*args):
        if "add" in args:
            work.mkdir()
        return "a" * 40

    def replace(number):
        lease = json.loads(marker.read_text())
        marker.write_text(json.dumps(dict(lease, dispatch_id="another-publish-dispatch")))
        return tick.Pickup(admitted)

    monkeypatch.setattr(tick, "git", git)
    monkeypatch.setattr(tick, "_issue_pickup", replace)
    with mock.patch.object(tick, "_launch_write_engine", return_value=None) as launch:
        assert not tick._dispatch_one_implementer(issue_number=6, issue_title="test")
    launch.assert_not_called()
    assert json.loads(marker.read_text())["dispatch_id"] == "another-publish-dispatch"


def test_unstarted_lease_cannot_shorten_a_live_engine_poll(issue_lease, monkeypatch):
    work, path, state = issue_lease
    path.write_text(json.dumps(state))
    monkeypatch.setattr(tick.time, "time", lambda: 100)
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 90)
    review = work.parent / "pr-7"
    review.mkdir()
    (review / "dispatch.json").write_text(json.dumps({
        "pr_number": 7, "stage": "review", "dispatch_id": "review-7",
        "engine": "codex", "deadline": 160, "pre_label": "ai:implemented",
        "base_ref": "main", "base_sha": "base", "head_sha": "head",
        "pid": 42, "pgid": 42, "start_time": 90,
    }))
    assert tick._compute_nearest_deadline_s() == 60


def test_unreadable_check_keeps_launch_deadline(issue_lease):
    work, path, _ = issue_lease
    path.mkdir()  # Controller read raises OSError even under a privileged test runner.
    assert tick._nearest_actionable_engine_deadline() == 123
    decision = tick._reconcile_one(6, str(work), tick._IMPLEMENTER_CONFIG, None)
    assert decision["action"] == "noop"
    assert (work / "dispatch.json").exists()


@pytest.mark.parametrize("record", ["pending", "different dispatch", "malformed", "missing"])
def test_ambiguous_launch_still_escalates(issue_lease, monkeypatch, record):
    work, path, state = issue_lease
    if record != "missing":
        if record == "pending":
            state["status"] = "pending"
        elif record == "different dispatch":
            state["dispatch"]["dispatch_id"] = "impl-6-publish-second"
        else:
            del state["candidate"]
        path.write_text(json.dumps(state))
    monkeypatch.setattr(tick, "gh_text", lambda *args: "OPEN")
    monkeypatch.setattr(tick, "gh_json", lambda *args: {"labels": [{"name": "ai:available"}]})
    assert tick._nearest_actionable_engine_deadline() == 123
    decision = tick._reconcile_one(6, str(work), tick._IMPLEMENTER_CONFIG, None)
    assert decision["action"] == "escalate" and decision["label"] == "ai:needs-human-decision"
    assert (work / "dispatch.json").exists()


def test_failed_launch_authorization_never_starts_an_engine(only_repo, tmp_path):
    repo, env = only_repo
    write_items(repo, {"issue:6": ["ai:available"]})
    (tmp_path / "sitecustomize.py").write_text("""
import sys
from pathlib import Path

def deny_activation(event, args):
    if event == "os.rename" and Path(args[1]).name == "implement-6.json" and Path(args[1]).exists():
        raise OSError("cannot commit launch authorization")

sys.addaudithook(deny_activation)
""")
    result = run_tick(repo, dict(env, PYTHONPATH=str(tmp_path)))
    assert result.returncode == 0, result.stderr
    assert items(repo)["issue:6"] == ["ai:available"]
    assert_no_launch(repo)
    assert any(e["action"] == "lease_write_failed" for e in log_entries(repo))


def test_queue_logs_each_refusal_without_writes(only_repo):
    repo, env = only_repo
    changes = ["waiting", "hidden", "goal", "closing", "foreign", "bot", "missing", "failed"]
    write_items(repo, {f"issue:{i}": ["ai:available"] for i in range(1, 9)})
    (repo / "pickup.json").write_text(json.dumps(dict(enumerate(changes, 1))))
    result = run_tick(repo, env)
    assert result.returncode == 0, result.stderr
    assert_no_launch(repo)
    reasons = {e["pr"]: e["reason"] for e in log_entries(repo) if e["action"] == "skip"}
    for i, word in enumerate(["waiting", "unresolvable", "Goal", "other/repo#1",
                              "another login", "bot", "no label event", "unknown"], 1):
        assert word in reasons[i]
    assert "queue=unknown" in result.stderr and "next_wake=270 stop=false" in result.stderr


def test_failed_issue_body_read_keeps_queue_awake_and_retries(only_repo):
    repo, env = only_repo
    quiet_after_one(env)
    write_items(repo, {"issue:6": ["ai:available"]})
    (repo / "fail-body-once-6").touch()
    env["LOOP_TEST_ISSUE_BODY"] = "Recovered requirements"
    work = repo / ".claude/worktrees/issue-6"

    first = run_tick(repo, env)
    assert first.returncode == 0, first.stderr
    assert_no_launch(repo)
    assert not work.exists()
    assert items(repo)["issue:6"] == ["ai:available"]
    assert any(e["pr"] == 6 and e["stage"] == "implement" and e["action"] == "skip"
               and "issue body" in e["reason"] for e in log_entries(repo))
    assert "in_flight=0 queue=true quiescent=false" in first.stderr
    assert "next_wake=270 stop=false" in first.stderr

    second = run_tick(repo, env)
    assert second.returncode == 0, second.stderr
    assert items(repo)["issue:6"] == ["ai:implementing"]
    wait_for_file(repo / "engine-started")
    assert sum(c[0] == "claude" for c in calls(repo)) == 1
    assert "Issue body:\nRecovered requirements" in (work / "prompt.txt").read_text()


def test_failed_issue_body_read_leaves_slot_for_next_empty_issue(only_repo):
    repo, env = only_repo
    write_items(repo, {"issue:6": ["ai:available"], "issue:8": ["ai:available"]})
    (repo / "fail-body-once-6").touch()
    env["LOOP_TEST_ISSUE_BODY"] = ""

    result = run_tick(repo, env)
    assert result.returncode == 0, result.stderr
    assert items(repo) == {"issue:6": ["ai:available"], "issue:8": ["ai:implementing"]}
    assert not (repo / ".claude/worktrees/issue-6").exists()
    work = repo / ".claude/worktrees/issue-8"
    assert (work / "dispatch.json").exists()
    wait_for_file(repo / "engine-started")
    assert "Issue body:\n\n" in (work / "prompt.txt").read_text()


def test_ready_issue_after_two_hundred_waiting_issues(only_repo):
    repo, env = only_repo
    write_items(repo, {f"issue:{n}": ["ai:available"] for n in range(201, 0, -1)})
    (repo / "pickup.json").write_text(json.dumps({n: "waiting" for n in range(201, 1, -1)}))
    result = run_tick(repo, env)
    assert result.returncode == 0, result.stderr
    assert [c[1:4] for c in calls(repo) if c[2:3] == ["edit"]] == [["issue", "edit", "1"]]
    assert items(repo)["issue:1"] == ["ai:implementing"]
    assert (repo / ".claude/worktrees/issue-1/dispatch.json").exists()
    assert len({e["pr"] for e in log_entries(repo) if "waiting" in e["reason"]}) == 200
    assert sum("cursor=100" in c and "label=ai:available" in c for c in calls(repo)) == 2


@pytest.mark.parametrize("change", ["waiting", "goal", "closing"])
def test_quiescent_queue_and_restart(only_repo, change):
    repo, env = only_repo
    quiet_after_one(env)
    write_items(repo, {"issue:6": ["ai:available"]})
    (repo / "pickup.json").write_text(json.dumps({"6": change}))
    stderr = run_until_reported_stop(repo, env, ["--loop"])
    assert "stop=true" in stderr and "consecutive quiescent heartbeats" in stderr
    assert_no_launch(repo)
    if change == "waiting":
        (repo / "pickup.json").write_text(json.dumps({"6": "resolved"}))
        line = running_loop(repo, env)
        assert "1 in-flight" in line
        assert items(repo)["issue:6"] == ["ai:implementing"]
        assert (repo / "engine-started").exists()


def test_only_names_waiting_issues_and_target_keeps_polling(only_repo):
    repo, env = only_repo
    quiet_after_one(env)
    write_items(repo, {f"issue:{n}": ["ai:available"] for n in (1, 6, 8)})
    (repo / "pickup.json").write_text(json.dumps({"6": "waiting", "8": "waiting"}))
    stderr = run_until_reported_stop(repo, env, ["--loop", "--only", "#6,#8"])
    line = next(s for s in stderr.splitlines() if s.startswith("tick-cadence:"))
    assert "--only list exhausted" in line and "stop=true" in line
    assert "issue #6" in line and "issue #8" in line and line.count("waiting") == 2
    line = running_loop(repo, env, "#6")
    assert "not terminal" in line and "waiting" in line and "next_wake=1800" in line
    assert_no_launch(repo)
    assert not any("number=1" in c or c[1:4] == ["issue", "view", "1"] for c in calls(repo))


# --- Helpers ---


def quiet_after_one(env):
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write("loop_quiescent_stop_after=1\n")


def running_loop(repo, env, *args):
    stderr = repo / "running.stderr"
    with stderr.open("w") as err:
        proc = subprocess.Popen(["bash", TICK_SH, "--loop", *args], cwd=repo, env=env,
                                stdout=err, stderr=err, start_new_session=True)
        try:
            lines = wait_for(lambda: cadence_lines(stderr), proc, stderr, timeout=90)
            assert "stop=false" in lines[0] and proc.poll() is None
            return lines[0]
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=10)


def assert_no_launch(repo):
    assert not (repo / "unexpected").exists()
    assert not (repo / "engine-started").exists()
    assert not list((repo / ".claude/worktrees").glob("*/dispatch.json"))
    assert not [c for c in calls(repo) if c[2:3] in (["edit"], ["comment"])]
