"""Operator entry-point tests for the local, read-only event feed."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import pytest

import events

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "skills/tick/pr-pipeline.sh"


@pytest.fixture
def consumer(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    repo = tmp_path / "consumer"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "https://github.com/example/consumer.git"], check=True)
    tools = tmp_path / "tools"
    tools.mkdir()
    calls = tmp_path / "external-calls"
    for name in ("gh", "claude", "codex"):
        shim = tools / name
        shim.write_text('#!/bin/sh\nprintf "%s\\n" "$0 $*" >> "$EVENT_TEST_CALLS"\nexit 99\n')
        shim.chmod(0o755)
    env = dict(os.environ, PR_PIPELINE_HOME=str(ROOT), PR_PIPELINE_PYTHON=sys.executable,
               PATH=f"{tools}{os.pathsep}{os.environ['PATH']}", EVENT_TEST_CALLS=str(calls),
               PYTHONDONTWRITEBYTECODE="1")
    env.pop("PIPELINE_REPO", None)
    return repo, env


def test_events_launcher_reads_consumer_logs_without_mutations_or_external_calls(consumer):
    repo, env = consumer
    append(repo, "tick-001.jsonl", row("launch", stage="implement", number=27,
           engine="claude", details={"model": "sonnet"}))
    before = snapshot(repo)
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(events) == 1
    assert events[0]["schema_version"] == 1
    assert events[0]["repo"] == "example/consumer"
    assert events[0]["event"] == "launch"
    assert events[0]["entity"] == "issue"
    assert events[0]["number"] == 27
    assert events[0]["details"]["model"] == "sonnet"
    assert "retained" in result.stderr.lower()
    assert snapshot(repo) == before
    assert not Path(env["EVENT_TEST_CALLS"]).exists()


def test_snapshot_commands_and_event_observation_cannot_lock_or_write(consumer, tmp_path):
    repo, env = consumer
    install = tmp_path / "separate install"
    shutil.copytree(ROOT / "skills", install / "skills",
                    ignore=shutil.ignore_patterns("__pycache__", "test*.py"))
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    env.update(PR_PIPELINE_HOME=str(install), PYTHONPATH=str(tmp_path))
    # Audit transient attempts too, even if a reader catches the error or
    # immediately removes a file. Exercise the real scripts without -B.
    (tmp_path / "sitecustomize.py").write_text('''import os, sys
def audit(event, args):
    if event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
        os._exit(91)
    if event in {"os.mkdir", "os.remove", "os.rename", "os.rmdir", "fcntl.flock", "fcntl.lockf"}:
        os._exit(92)
sys.addaudithook(audit)
''')
    append(repo, "tick-001.jsonl", row("tick_complete", ts=10))
    root = repo / ".claude/worktrees"
    (root / ".tick.lock").touch()
    (root / "issue-7").mkdir()
    (root / "issue-7/dispatch.json").write_text("{")
    tick_dir = install / "skills/tick"
    launcher = ["bash", str(tick_dir / "pr-pipeline.sh")]
    before = snapshot(repo), snapshot(install)
    with (root / ".tick.lock").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for command in (
            [*launcher, "tick", "engine-progress", "--json", "--wt-root", ".claude/worktrees"],
            [sys.executable, str(tick_dir / "lib/pipeline.py"), "dispatch-scope",
             "--json", "--log-dir", ".claude/worktrees/.tick-log"],
            # Cover the shell before Python starts. Bash 3.2 writes even short
            # here-strings to disk. A zero file size limit still permits pipes.
            ["bash", "-c", 'ulimit -f 0 && exec "$@"', "observer", *launcher, "events", "--json"],
        ):
            result = subprocess.run(command, cwd=repo, env=env, text=True, capture_output=True, timeout=15)
            assert result.returncode == 0, (command, result.stderr)
            output = result.stderr if "events" in command else result.stdout
            assert json.loads(output)["schema_version"] == 1
    assert (snapshot(repo), snapshot(install)) == before
    assert not Path(env["EVENT_TEST_CALLS"]).exists()


@pytest.mark.parametrize("target, expected", [("#27", [27, 27, 99]), ("pr:99", [99])])
def test_events_filters_linked_issue_history_and_orders_retained_records(consumer, target, expected):
    repo, _ = consumer
    append(repo, "tick-002.jsonl", row("launch", stage="review", number=99, ts=3),
           row("launch", stage="review", number=100, ts=4))
    append(repo, "tick-001.jsonl", row("launch", stage="implement", number=27, ts=1),
           row("pr_handoff", stage="implement", number=27, ts=2,
               details={"issue_number": 27, "pr_number": 99, "created": True}))
    result = run_events(consumer, "--json", target)
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert [e["number"] for e in events] == expected
    assert [e["ts"] for e in events] == sorted(e["ts"] for e in events)
    assert "incomplete" in result.stderr.lower() or "unavailable" in result.stderr.lower()


def test_events_text_is_readable_and_does_not_claim_intended_actions_succeeded(consumer):
    repo, _ = consumer
    append(repo, "tick-001.jsonl", row("engine_result_summary", stage="implement", number=27,
        details={"harvest_action": "create_pr", "result_excerpt": "SECRET raw output",
                 "duration_ms": 54000, "usage": {"reported_cost": {"amount": 1.25, "unit": "USD"}}}))
    result = run_events(consumer)
    assert result.returncode == 0, result.stderr
    assert "issue #27" in result.stdout
    assert "result reported" in result.stdout
    assert "1.25 USD" in result.stdout
    assert "54s" in result.stdout
    assert "PR opened" not in result.stdout
    assert "SECRET" not in result.stdout


@pytest.mark.parametrize("action, details, expected", [
    ("pr_handoff", {"issue_number": 27, "pr_number": 99, "created": False}, "pr_handoff"),
    ("review_handoff", {"label": "ai:changes-requested", "outcome": "request_changes"}, "review_handoff"),
    ("revision_handoff", {"label": "ai:revised", "head_sha": "abc"}, "revision_handoff"),
    ("transient_revert", {"failure_class": "quota", "cooldown_until": 3600}, "retry"),
    ("cooldown_skip", {"domain": "claude", "cooldown_until": 3600}, "cooldown"),
    ("engine_stalled", {"progress_age_seconds": 2000}, "stalled"),
    ("notify_terminal_label", {"entity": "pr", "label": "ai:needs-human-decision"}, "terminal"),
    ("loop_quiescent_stop", {}, "stopped"),
    ("loop_only_stop", {}, "stopped"),
    ("loop_target_stop", {}, "stopped"),
    ("mission_control_ready", {"url": "http://127.0.0.1:8765"}, "mission_control"),
    ("mission_control_failed", {}, "mission_control"),
    ("kill_failed", {}, "attention"),
    ("fixer_confirmation_blocked", {}, "attention"),
    ("escalation_comment_retry", {}, "attention"),
    ("corrupt_marker_escalate", {}, "attention"),
    ("startup_failed", {}, "startup_failure"),
    ("tick_crash", {}, "crash"),
    ("reviewer_skill_observation", {"usage": {"status": "unavailable"}}, "result"),
])
def test_events_covers_operator_events_with_nullable_usage(consumer, action, details, expected):
    repo, _ = consumer
    stage = {"pr_handoff": "implement", "revision_handoff": "fix"}.get(action, "review")
    append(repo, "tick-001.jsonl", row(action, stage=stage, number=27, details=details))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    event = json.loads(result.stdout)
    assert event["event"] == expected
    if expected == "result":
        assert event["details"]["reported_cost"] is None
        assert event["details"]["duration_ms"] is None


@pytest.mark.parametrize("observations", [
    {},
    {"rounds": None, "max_iterations": None, "finding_counts": None},
    {"rounds": True, "max_iterations": -1, "finding_counts": {"blocker": 0}},
    {"rounds": 1.5, "max_iterations": "5", "finding_counts": {"blocker": False, "major": 0, "minor": 0}},
])
def test_events_old_or_invalid_review_observations_remain_unknown(consumer, observations):
    repo, _ = consumer
    append(repo, "tick-001.jsonl",
           row("review_handoff", stage="review", number=27,
               details={"label": "ai:changes-requested", **observations}),
           row("notify_terminal_label", stage="fix", number=27,
               details={"entity": "pr", "label": "ai:max-iterations", **observations}))
    result = run_events(consumer, "--json", "pr:27")
    assert result.returncode == 0, result.stderr
    handoff, terminal = [json.loads(line) for line in result.stdout.splitlines()]
    for event in (handoff, terminal):
        assert event["schema_version"] == 1
        assert event["details"]["rounds"] is None
        assert event["details"]["max_iterations"] is None
    assert handoff["details"]["finding_counts"] is None
    health = json.loads(result.stderr)
    assert health["status"] == ("degraded" if observations.get("rounds") is not None else "ok")


@pytest.mark.parametrize("deadline, expected", [(1200, 1200), (None, None), ("soon", None)])
def test_events_stall_reports_time_to_deadline(consumer, deadline, expected):
    repo, _ = consumer
    append(repo, "tick-001.jsonl", row("engine_stalled", stage="review", number=81, details={
        "progress_age_seconds": 900, "seconds_to_deadline": deadline}))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    details = json.loads(result.stdout)["details"]
    assert details == {"progress_age_seconds": 900, "seconds_to_deadline": expected}


def test_events_escalation_decisions_are_not_reported_as_outcomes(consumer):
    # A decision is logged before its action runs; only the label proves it.
    repo, _ = consumer
    for action in ("escalate", "kill_escalate"):
        entry = row(action, stage="fix", number=81)
        entry["reason"] = "hung"
        append(repo, "tick-001.jsonl", entry)
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


def test_events_confirmed_escalation_carries_the_same_ticks_decision_reason(consumer):
    repo, _ = consumer
    decision = row("kill_escalate", stage="review", number=81, ts=1)
    decision["reason"] = "hung"
    terminal = {"entity": "pr", "label": "ai:needs-human-decision"}
    append(repo, "tick-001.jsonl", decision,
           row("notify_terminal_label", stage="review", number=81, ts=2, details=terminal))
    # A later tick's escalation with no decision record gets no stale reason.
    append(repo, "tick-002.jsonl",
           row("notify_terminal_label", stage="review", number=81, ts=3, details=terminal))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert [(e["event"], e["details"]) for e in events] == [
        ("terminal", {"label": "ai:needs-human-decision", "reason": "hung"}),
        ("terminal", {"label": "ai:needs-human-decision", "reason": None}),
    ]
    assert events[0]["message"] == "terminal label: ai:needs-human-decision; escalated: hung"


def test_events_show_only_confirmed_recovery_with_bounded_details(consumer):
    repo, _ = consumer
    requeue = row("revert_confirmed", stage="implement", number=27, details={
        "entity": "issue", "from_label": "ai:implementing", "to_label": "ai:available\n",
        "raw": "private",
    })
    requeue["reason"] = "stale\x1b"
    append(repo, "tick-001.jsonl",
           *(row(action, stage="implement", number=27) for action in (
               "revert", "human_hold_retained", "stale_label_retained", "held_result_comment_failed",
           )),
           requeue,
           row("held_result_published", stage="fix", number=81, dispatch_id="d2",
               details={"outcome": "DONE\t" + "x" * 250, "result": "private"}))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    assert "private" not in result.stdout
    queued, held = map(json.loads, result.stdout.splitlines())
    assert [(e["schema_version"], e["event"], e["entity"], e["number"], e["stage"], e["dispatch_id"])
            for e in (queued, held)] == [
        (1, "requeued", "issue", 27, "implement", "d1"),
        (1, "held_result_published", "pr", 81, "fix", "d2"),
    ]
    assert queued["details"] == {"reason": "stale ", "from_label": "ai:implementing",
                                 "to_label": "ai:available "}
    assert held["details"] == {"outcome": "DONE " + "x" * 235}
    assert "requeued" in queued["message"] and "ai:available" in queued["message"]
    assert "held result published" in held["message"] and "DONE" in held["message"]


def test_events_recovery_keeps_legacy_identity_and_unknown_observations(consumer):
    repo, _ = consumer
    append(repo, "tick-001.jsonl",
           {"ts": 1, "action": "held_result_published", "pr": 27, "stage": "implement"},
           {"ts": 2, "action": "revert_confirmed", "pr": 27, "details": {"entity": "issue"}},
           row("held_result_published", number=27, stage="implement", ts=3, dispatch_id="unknown",
               details={"outcome": None}))
    result = run_events(consumer, "--json", "#27")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stderr)["status"] == "ok"
    assert [(e["event"], e["stage"], e["dispatch_id"], e["details"])
            for e in map(json.loads, result.stdout.splitlines())] == [
        ("held_result_published", "implement", None, {"outcome": None}),
        ("requeued", "", None, {"reason": None, "from_label": None, "to_label": None}),
        ("held_result_published", "implement", None, {"outcome": None}),
    ]


@pytest.mark.parametrize("action, kind", [
    ("revert_confirmed", "requeued"),
    ("held_result_published", "held_result_published"),
])
def test_events_recovery_ends_attention_once_in_follow_and_replay(consumer, action, kind):
    repo, _ = consumer
    failure = row("kill_failed", stage="fix", number=81)
    other = row("kill_failed", stage="fix", number=82)
    confirmation = row(action, stage="fix", number=81, ts=3, details={
        "outcome": "FIXES_PUSHED_RECHECK_NEEDED", "to_label": "ai:changes-requested",
    })
    append(repo, "tick-001.jsonl", failure, other)
    with following(consumer) as lines:
        live = [json.loads(lines.get(timeout=10)) for _ in range(2)]
        append(repo, "tick-002.jsonl", dict(failure, ts=2), confirmation,
               dict(failure, ts=4), dict(other, ts=4),
               # A replay must not resolve the episode that started at t=4.
               dict(confirmation, ts=5), dict(confirmation, ts=5, details={}),
               dict(failure, ts=6),
               dict(confirmation, ts=7, dispatch_id="d2"))
        live.extend(json.loads(lines.get(timeout=10)) for _ in range(3))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    replay = list(map(json.loads, result.stdout.splitlines()))
    assert [(e["event"], e["number"], e["ts"]) for e in replay] == [
        ("attention", 81, 1), ("attention", 82, 1), (kind, 81, 3),
        ("attention", 81, 4), (kind, 81, 7),
    ]
    assert live == replay


def test_events_failed_termination_is_one_attention_event_until_it_escalates(consumer):
    # Termination fails on two ticks, then succeeds on a third.
    repo, _ = consumer
    for tick, ts in (("tick-001.jsonl", 1), ("tick-002.jsonl", 2)):
        decision = row("kill_escalate", stage="review", number=81, ts=ts)
        decision["reason"] = "hung"
        failure = row("kill_failed", stage="review", number=81, ts=ts)
        failure["reason"] = "hung engine: terminate_process returned False"
        append(repo, tick, decision, failure)
    decision = row("kill_escalate", stage="review", number=81, ts=3)
    decision["reason"] = "hung"
    append(repo, "tick-003.jsonl", decision,
           row("notify_terminal_label", stage="review", number=81, ts=3,
               details={"entity": "pr", "label": "ai:needs-human-decision"}))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert [(e["event"], e["ts"]) for e in events] == [("attention", 1), ("terminal", 3)]
    assert events[0]["details"] == {"reason": "hung engine: terminate_process returned False",
                                    "source_action": "kill_failed"}
    assert events[0]["message"] == (
        "needs attention: engine termination failed: hung engine: terminate_process returned False")
    assert events[1]["details"]["reason"] == "hung"


def test_events_held_escalation_publication_is_one_attention_event(consumer):
    repo, _ = consumer
    for tick, ts in (("tick-001.jsonl", 1), ("tick-002.jsonl", 2)):
        decision = row("escalate", stage="review", number=81, ts=ts, dispatch_id="")
        decision["reason"] = "dispatch setup failed"
        held = row("escalation_comment_retry", stage="review", number=81, ts=ts, dispatch_id="")
        held["reason"] = "holding the pre-dispatch label until the escalation is published"
        append(repo, tick, decision, held)
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert [e["event"] for e in events] == ["attention"]
    assert events[0]["message"].startswith("needs attention: escalation not yet published")


def test_fixer_confirmation_milestones_survive_cursor_restart_without_repeating(consumer):
    repo, _ = consumer
    cursor = mark(consumer)
    for index, (action, message) in enumerate([
        ("fixer_confirmation_delayed", "Git confirmed the push"),
        ("fixer_confirmation_recovered", "GitHub confirmed the published head"),
    ]):
        record = row(action, stage="fix", number=7, dispatch_id="fix-7", ts=index + 1)
        append(repo, "tick-001.jsonl", record)
        event = json.loads(run_events(consumer, "--milestones", "--cursor", cursor, "--json").stdout)
        assert event["event"] == action and message in event["message"]
        append(repo, "tick-002.jsonl", record)
        assert run_events(consumer, "--milestones", "--cursor", cursor, "--json").stdout == ""


def test_events_milestones_report_records_written_after_the_mark(consumer):
    repo, _ = consumer
    append(repo, "tick-001.jsonl", row("launch", stage="implement", number=27))
    cursor = mark(consumer)
    # Written before any watch runs, as on a loop's first tick.
    append(repo, "tick-001.jsonl",
           row("engine_result_summary", stage="implement", number=27, ts=5),
           row("cooldown_skip", stage="implement", number=28, ts=5))
    append(repo, "tick-002.jsonl",
           row("launch", stage="review", number=99, ts=5, dispatch_id="d2"),
           row("engine_stalled", stage="review", number=99, ts=6, dispatch_id="d2",
               details={"progress_age_seconds": 900}),
           row("kill_failed", stage="review", number=98, ts=6),
           row("notify_terminal_label", stage="review", number=99, ts=7,
               details={"entity": "pr", "label": "ai:ready-for-human"}))
    first = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert first.returncode == 0, first.stderr
    assert [(e["event"], e["number"]) for e in map(json.loads, first.stdout.splitlines())] == [
        ("launch", 99), ("stalled", 99), ("attention", 98), ("terminal", 99),
    ]
    # The cursor advanced, including the attention episode already reported.
    append(repo, "tick-003.jsonl", row("kill_failed", stage="review", number=98, ts=8))
    again = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert again.returncode == 0, again.stderr
    assert again.stdout == ""


def test_wait_returns_one_milestone_batch_before_loop_exit(consumer, tmp_path):
    repo, env = consumer
    cursor = mark(consumer)
    completion = tmp_path / "loop.exit"
    append(repo, "tick-001.jsonl", row("tick_complete"),
           row("launch", stage="review", number=226, ts=2),
           row("revert_confirmed", stage="fix", number=81, ts=3),
           row("held_result_published", stage="review", number=12, ts=4),
           row("launch", stage="review", number=227, ts=5))
    result = run_events(consumer, "--milestones", "--cursor", cursor, "--wait", completion, "--json")
    assert result.returncode == 0, result.stderr
    assert [(e["event"], e["number"]) for e in map(json.loads, result.stdout.splitlines())] == [
        ("launch", 226), ("held_result_published", 12), ("launch", 227)]
    assert not completion.exists() and not Path(env["EVENT_TEST_CALLS"]).exists()
    assert run_events(consumer, "--milestones", "--cursor", cursor).stdout == ""


@pytest.mark.parametrize("fresh", [True, False])
def test_wait_stays_quiet_until_a_selected_milestone(consumer, tmp_path, monkeypatch, capsys, fresh):
    repo, _ = consumer
    log = repo / ".claude/worktrees/.tick-log/tick-001.jsonl"
    if not fresh:
        append(repo, log.name, row("launch", stage="review", number=226))
    cursor = mark(consumer)
    completion = tmp_path / "loop.exit"
    monkeypatch.setattr(sys, "argv", ["events", "--repo", "example/consumer", "--log-dir", str(log.parent),
                        "--milestones", "--cursor", cursor, "--wait", str(completion), "--json", "pr:226"])
    quiet = [
        row("tick_complete", ts=2),
        row("launch", stage="review", number=99, ts=3),
        row("engine_result_summary", stage="review", number=226, ts=4),
        row("notify_terminal_label", stage="review", number=226, ts=5,
            details={"entity": "pr", "label": "ai:max-iterations", "rounds": 5, "max_iterations": 5}),
    ]

    def next_scan(seconds):
        assert seconds == events.POLL_SECONDS
        assert capsys.readouterr() == ("", "")
        append(repo, log.name, quiet.pop(0))

    monkeypatch.setattr(events.time, "sleep", next_scan)
    assert events.main() == 0
    output = capsys.readouterr()
    event = json.loads(output.out)
    assert event["number"] == 226 and event["details"]["label"] == "ai:max-iterations"
    assert event["details"]["rounds"] == event["details"]["max_iterations"] == 5
    health = json.loads(output.err)
    assert health["record_type"] == "reader_health" and health["status"] == "ok"
    assert "no retained tick logs" not in output.err
    assert not quiet


def test_wait_read_failure_keeps_last_quiet_scan_and_cursor_for_retry(consumer, tmp_path, monkeypatch, capsys):
    repo, _ = consumer
    log = append(repo, "tick-001.jsonl", row("tick_complete"))
    cursor = mark(consumer)
    before = Path(cursor).read_bytes()
    completion = tmp_path / "loop.exit"
    monkeypatch.setattr(sys, "argv", ["events", "--repo", "example/consumer", "--log-dir", str(log.parent),
                        "--milestones", "--cursor", cursor, "--wait", str(completion), "--json"])
    broken = log.parent / "tick-002.jsonl"

    def fail_next_scan(seconds):
        assert capsys.readouterr() == ("", "")
        append(repo, log.name, row("launch", stage="review", number=226, ts=2))
        broken.symlink_to(tmp_path / "missing")

    with monkeypatch.context() as scoped:
        scoped.setattr(events.time, "sleep", fail_next_scan)
        assert events.main() == 1
    output = capsys.readouterr()
    health = json.loads(output.err)
    assert not output.out and health["status"] == "unreadable"
    assert health["last_successful_poll_at"] is not None
    assert Path(cursor).read_bytes() == before
    broken.unlink()
    result = run_events(consumer, "--milestones", "--cursor", cursor, "--wait", completion, "--json")
    assert json.loads(result.stdout)["number"] == 226


@pytest.mark.parametrize("final_event", [False, True])
def test_wait_scans_after_exit_even_without_a_stop_record(consumer, tmp_path, monkeypatch, capsys, final_event):
    repo, _ = consumer
    log = append(repo, "tick-001.jsonl", row("tick_complete"))
    cursor = mark(consumer)
    completion = tmp_path / "loop.exit"
    monkeypatch.setattr(sys, "argv", ["events", "--repo", "example/consumer", "--log-dir", str(log.parent),
                        "--milestones", "--cursor", cursor, "--wait", str(completion)])
    original = events.EventReader.poll

    def exit_during_scan(reader):
        batch = original(reader)
        if not completion.exists():
            if final_event:
                append(repo, log.name, row("launch", stage="review", number=226, ts=2))
            completion.write_text("5\n")
        return batch

    def next_scan(seconds):
        assert capsys.readouterr() == ("", "")
        assert reader_sleeps.pop() == seconds

    reader_sleeps = [events.POLL_SECONDS]
    monkeypatch.setattr(events.EventReader, "poll", exit_during_scan)
    monkeypatch.setattr(events.time, "sleep", next_scan)
    assert events.main() == 0
    output = capsys.readouterr()
    assert ("pr #226" in output.out) == final_event
    assert "Retained local history" in output.err
    assert completion.read_text() == "5\n"
    assert not reader_sleeps


def test_wait_reports_the_review_limit_and_keeps_later_runs_separate(consumer, tmp_path):
    repo, _ = consumer
    cursor = mark(consumer)
    completion = tmp_path / "loop.exit"
    append(repo, "tick-001.jsonl",
           row("notify_terminal_label", stage="review", number=226, ts=1,
               details={"entity": "pr", "label": "ai:max-iterations", "rounds": 5, "max_iterations": 5}),
           row("loop_target_stop", ts=2),
           row("launch", stage="review", number=228, ts=3))
    completion.write_text("0\n")
    result = run_events(consumer, "--milestones", "--cursor", cursor, "--wait", completion)
    assert result.returncode == 0, result.stderr
    terminal, stop = result.stdout.splitlines()
    assert "pr #226" in terminal and "ai:max-iterations" in terminal and "5/5" in terminal
    assert "loop stopped" in stop
    remaining = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert json.loads(remaining.stdout)["number"] == 228


@pytest.mark.parametrize("invalid", ["cursor", "directory", "missing parent", "symlink", "hard link"])
def test_wait_refuses_an_unusable_exit_path_without_losing_milestones(consumer, tmp_path, invalid):
    repo, _ = consumer
    cursor = shutil.copyfile(mark(consumer), tmp_path / "cursor")
    completion = {"cursor": cursor, "directory": tmp_path, "missing parent": tmp_path / "gone/exit"}.get(
        invalid, tmp_path / "exit")
    if invalid == "symlink":
        completion.symlink_to(tmp_path / "absent")
    if invalid == "hard link":
        completion.hardlink_to(cursor)
    append(repo, "tick-001.jsonl", row("tick_crash"))
    result = run_events(consumer, "--milestones", "--cursor", cursor, "--wait", completion)
    assert result.returncode != 0 and not result.stdout
    assert "exit file" in result.stderr
    remaining = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert json.loads(remaining.stdout)["event"] == "crash"


def test_events_milestones_report_held_publication_once_and_keep_following(consumer):
    repo, _ = consumer
    failure = row("kill_failed", stage="implement", number=27)
    held = row("held_result_published", stage="review", number=81, ts=3)
    append(repo, "tick-001.jsonl", failure)
    cursor = mark(consumer)
    append(repo, "tick-002.jsonl",
           row("revert_confirmed", stage="implement", number=27, ts=2),
           held, dict(failure, ts=4))
    with following(consumer, "--milestones", "--cursor", cursor) as lines:
        assert json.loads(lines.get(timeout=10))["event"] == "held_result_published"
        # The filtered requeue still ends the episode from before the mark.
        assert json.loads(lines.get(timeout=10))["event"] == "attention"
        append(repo, "tick-003.jsonl", dict(held, ts=5), row("loop_only_stop", ts=6))
        assert json.loads(lines.get(timeout=10))["event"] == "stopped"
        wait_for(lambda: len(json.loads(Path(cursor).read_text())["files"]) == 3)
    append(repo, "tick-004.jsonl", dict(held, ts=7), dict(failure, ts=8))
    resumed = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert resumed.returncode == 0, resumed.stderr
    assert resumed.stdout == ""


def test_events_milestones_rearm_reports_records_written_while_unwatched(consumer):
    repo, env = consumer
    cursor = mark(consumer)
    marked = Path(cursor).read_text()
    append(repo, "tick-001.jsonl", row("launch", stage="implement", number=27, ts=2))
    proc = subprocess.Popen(["bash", str(LAUNCHER), "events", "--follow", "--milestones",
                             "--cursor", cursor, "--json"], cwd=repo, env=env, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        assert json.loads(proc.stdout.readline())["event"] == "launch"
        wait_for(lambda: Path(cursor).read_text() != marked)
    finally:
        proc.terminate()  # The watch expires.
        proc.wait(timeout=10)
        proc.stdout.close()
    append(repo, "tick-001.jsonl",
           row("notify_terminal_label", stage="implement", number=27, ts=3,
               details={"entity": "issue", "label": "ai:needs-human-decision"}))
    append(repo, "tick-002.jsonl", row("loop_only_stop", ts=4, dispatch_id=""),
           row("launch", stage="implement", number=30, ts=5, dispatch_id="d3"))
    rearmed = subprocess.run(["bash", str(LAUNCHER), "events", "--follow", "--milestones",
                              "--cursor", cursor, "--json"], cwd=repo, env=env, text=True,
                             capture_output=True, timeout=15)
    assert rearmed.returncode == 0, rearmed.stderr
    assert [e["event"] for e in map(json.loads, rearmed.stdout.splitlines())] == [
        "terminal", "stopped"]


@pytest.mark.parametrize("action", ["tick_crash", "startup_probe_failed"])
def test_events_milestones_end_after_a_loop_ending_failure(consumer, action):
    repo, _ = consumer
    cursor = mark(consumer)
    append(repo, "tick-001.jsonl", row(action, ts=3, dispatch_id=""))
    result = run_events(consumer, "--follow", "--milestones", "--cursor", cursor)
    assert result.returncode == 0, result.stderr
    assert len(result.stdout.splitlines()) == 1


def test_events_milestones_deliver_the_mission_control_link_and_keep_following(consumer):
    repo, _ = consumer
    cursor = mark(consumer)
    failed = row("mission_control_failed", ts=2, dispatch_id="")
    failed["reason"] = "Port 8765 is already in use."
    append(repo, "tick-001.jsonl",
           row("mission_control_ready", ts=1, dispatch_id="", details={"url": "http://127.0.0.1:8765"}),
           failed, row("launch", stage="implement", number=30, ts=3))
    result = run_events(consumer, "--milestones", "--cursor", cursor, "--json", "#30")
    assert result.returncode == 0, result.stderr
    ready, failure, launch = map(json.loads, result.stdout.splitlines())
    assert (ready["entity"], ready["number"], ready["details"]["url"]) == ("pipeline", None, "http://127.0.0.1:8765")
    assert ready["message"] == "Mission Control: http://127.0.0.1:8765"
    assert failure["details"] == {"url": None, "reason": "Port 8765 is already in use."}
    assert failure["message"] == "Mission Control did not start: Port 8765 is already in use."
    assert launch["event"] == "launch"


def test_events_milestones_keep_records_after_a_stop_for_the_next_reader(consumer):
    repo, _ = consumer
    cursor = mark(consumer)
    append(repo, "tick-001.jsonl", row("loop_only_stop", ts=2, dispatch_id=""))
    append(repo, "tick-002.jsonl", row("launch", stage="implement", number=30, ts=3, dispatch_id="d3"))
    first = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert first.returncode == 0, first.stderr
    assert [e["event"] for e in map(json.loads, first.stdout.splitlines())] == ["stopped"]
    second = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert second.returncode == 0, second.stderr
    assert [e["event"] for e in map(json.loads, second.stdout.splitlines())] == ["launch"]


@pytest.mark.parametrize("change", ["rewrite", "replace", "legacy cursor"])
def test_events_milestones_detect_a_log_rewritten_after_the_mark(consumer, change):
    repo, _ = consumer
    path = append(repo, "tick-001.jsonl", row("launch", stage="implement", number=27))
    cursor = mark(consumer)
    if change == "legacy cursor":
        state = json.loads(Path(cursor).read_text())
        del state["files"][0]["name"], state["files"][0]["incomplete"]
        Path(cursor).write_text(json.dumps(state))
    entry = row("launch", stage="implement", number=28)
    if change == "replace":
        append(repo, "replacement", entry).replace(path)
    else:
        path.write_text(json.dumps(entry) + "\n")
    result = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert result.returncode == 0, result.stderr
    assert [json.loads(line)["number"] for line in result.stdout.splitlines()] == [28]
    assert "replaced or truncated" in result.stderr
    again = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert again.returncode == 0 and not again.stdout
    assert json.loads(again.stderr)["incomplete_logs"] == [path.name]


@pytest.mark.parametrize("field,value", [("name", "../tick-001.jsonl"), ("incomplete", "false")])
def test_events_milestones_reject_invalid_log_metadata(consumer, field, value):
    repo, _ = consumer
    append(repo, "tick-001.jsonl", row("launch", number=1))
    cursor = Path(mark(consumer))
    state = json.loads(cursor.read_text())
    state["files"][0][field] = value
    cursor.write_text(json.dumps(state))
    result = run_events(consumer, "--milestones", "--cursor", str(cursor))
    assert result.returncode == 2 and "cannot read milestone cursor" in result.stderr


def test_events_mark_prints_a_new_cursor_without_touching_the_repo(consumer):
    repo, env = consumer
    append(repo, "tick-001.jsonl", row("launch", stage="implement", number=27))
    before = snapshot(repo)
    first, second = mark(consumer), mark(consumer)
    assert first != second and Path(first).is_file() and Path(second).is_file()
    assert snapshot(repo) == before
    assert not Path(env["EVENT_TEST_CALLS"]).exists()


@pytest.mark.parametrize("args, message", [
    (["--wait", "exit"], "--wait requires --milestones"),
    (["--mark", "--wait", "exit"], "--mark takes no other option"),
    (["--milestones", "--cursor", "mark", "--wait", "exit", "--follow"], "--wait"),
    (["--follow", "--milestones"], "--milestones requires --cursor"),
    (["--cursor", "x.json"], "--cursor requires --milestones"),
    (["--mark", "--follow"], "--mark takes no other option"),
    (["--milestones", "--cursor", "missing.json"], "cannot read milestone cursor"),
])
def test_events_milestone_options_fail_closed(consumer, args, message):
    result = run_events(consumer, *args)
    assert result.returncode == 2
    assert message in result.stderr


@pytest.mark.parametrize("content", ["not json", '{"version": 1, "repo": "other/repo", "files": []}'])
def test_events_milestones_reject_an_unusable_cursor(consumer, tmp_path, content):
    cursor = tmp_path / "cursor.json"
    cursor.write_text(content)
    result = run_events(consumer, "--milestones", "--cursor", str(cursor))
    assert result.returncode == 2
    assert "cannot read milestone cursor" in result.stderr


def test_events_milestones_resume_keeps_issue_linkage_delivered_before_the_restart(consumer):
    repo, _ = consumer
    cursor = mark(consumer)
    append(repo, "tick-001.jsonl",
           row("pr_handoff", stage="implement", number=27, ts=2,
               details={"issue_number": 27, "pr_number": 99, "created": True}),
           row("launch", stage="review", number=99, ts=3, dispatch_id="d2"))
    first = run_events(consumer, "--milestones", "--cursor", cursor, "--json", "#27")
    assert first.returncode == 0, first.stderr
    assert [(e["event"], e["number"]) for e in map(json.loads, first.stdout.splitlines())] == [
        ("launch", 99)]
    append(repo, "tick-002.jsonl",
           row("notify_terminal_label", stage="review", number=99, ts=4,
               details={"entity": "pr", "label": "ai:ready-for-human"}))
    resumed = run_events(consumer, "--milestones", "--cursor", cursor, "--json", "#27")
    assert resumed.returncode == 0, resumed.stderr
    assert [(e["event"], e["number"]) for e in map(json.loads, resumed.stdout.splitlines())] == [
        ("terminal", 99)]


def test_events_milestones_resume_keeps_a_pr_event_that_linkage_selects_later(consumer):
    # Late linkage: a PR event the filter could not select yet stays undelivered.
    repo, _ = consumer
    cursor = mark(consumer)
    append(repo, "tick-001.jsonl", row("launch", stage="review", number=99, ts=2, dispatch_id="d2"))
    first = run_events(consumer, "--milestones", "--cursor", cursor, "--json", "#27")
    assert first.returncode == 0, first.stderr
    assert first.stdout == ""
    append(repo, "tick-002.jsonl",
           row("pr_handoff", stage="implement", number=27, ts=3,
               details={"issue_number": 27, "pr_number": 99, "created": False}))
    resumed = run_events(consumer, "--milestones", "--cursor", cursor, "--json", "#27")
    assert resumed.returncode == 0, resumed.stderr
    assert [(e["event"], e["number"]) for e in map(json.loads, resumed.stdout.splitlines())] == [
        ("launch", 99)]


def test_events_milestones_resume_joins_a_model_record_delivered_before_the_restart(consumer):
    repo, _ = consumer
    cursor = mark(consumer)
    append(repo, "tick-001.jsonl", row("model_resolved", stage="review", number=99, engine="codex",
                                       details={"model": "review-model", "effort": "high"}))
    first = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert first.returncode == 0, first.stderr
    assert first.stdout == ""
    append(repo, "tick-001.jsonl", row("launch", stage="review", number=99, engine="codex", ts=2))
    resumed = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert resumed.returncode == 0, resumed.stderr
    assert [json.loads(line)["details"] for line in resumed.stdout.splitlines()] == [
        {"model": "review-model", "effort": "high"}]


def test_events_milestones_resume_keeps_an_escalation_reason_delivered_before_the_restart(consumer):
    repo, _ = consumer
    cursor = mark(consumer)
    decision = row("kill_escalate", stage="review", number=81, ts=2)
    decision["reason"] = "hung"
    append(repo, "tick-001.jsonl", decision)
    first = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert first.returncode == 0, first.stderr
    append(repo, "tick-001.jsonl",
           row("notify_terminal_label", stage="review", number=81, ts=3,
               details={"entity": "pr", "label": "ai:needs-human-decision"}))
    resumed = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert resumed.returncode == 0, resumed.stderr
    assert [json.loads(line)["details"] for line in resumed.stdout.splitlines()] == [
        {"label": "ai:needs-human-decision", "reason": "hung"}]


@pytest.mark.parametrize("cursor_from", ["resumed", "marked after recovery"])
def test_events_attention_reports_a_failure_again_after_the_item_recovered(consumer, cursor_from):
    # Publication fails, a retry lands the label, and a later attempt fails again.
    repo, _ = consumer
    cursor = mark(consumer)
    append(repo, "tick-001.jsonl", *held_escalation(81, ts=2))
    first = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert first.returncode == 0, first.stderr
    assert [e["event"] for e in map(json.loads, first.stdout.splitlines())] == ["attention"]
    append(repo, "tick-002.jsonl", row("notify_terminal_label", stage="review", number=81, ts=3,
                                       dispatch_id="", details={"entity": "pr",
                                                                "label": "ai:needs-human-decision"}))
    second = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert second.returncode == 0, second.stderr
    assert [e["event"] for e in map(json.loads, second.stdout.splitlines())] == ["terminal"]
    if cursor_from == "marked after recovery":
        cursor = mark(consumer)
    append(repo, "tick-003.jsonl", *held_escalation(81, ts=4))
    later = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert later.returncode == 0, later.stderr
    assert [(e["event"], e["ts"]) for e in map(json.loads, later.stdout.splitlines())] == [
        ("attention", 4)]


@pytest.mark.parametrize("ending, details", [
    ("launch", {}),
    ("review_handoff", {"label": "ai:changes-requested"}),
])
def test_events_attention_episode_ends_at_a_new_attempt_or_handoff(consumer, ending, details):
    repo, _ = consumer
    append(repo, "tick-001.jsonl", row("kill_failed", stage="review", number=81, ts=1))
    append(repo, "tick-002.jsonl", row(ending, stage="review", number=81, ts=3, dispatch_id="d2",
                                       details=details))
    append(repo, "tick-003.jsonl", row("kill_failed", stage="review", number=81, ts=4))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    assert [(e["event"], e["ts"]) for e in map(json.loads, result.stdout.splitlines())
            if e["event"] == "attention"] == [("attention", 1), ("attention", 4)]


def test_events_failed_terminal_relabel_is_attention_until_the_label_lands(consumer):
    repo, _ = consumer
    for tick, ts in (("tick-001.jsonl", 1), ("tick-002.jsonl", 2)):
        decision = row("escalate", stage="review", number=81, ts=ts, dispatch_id="")
        decision["reason"] = "dispatch setup failed"
        failed = row("terminal_label_failed", stage="review", number=81, ts=ts, dispatch_id="",
                     details={"entity": "pr", "label": "ai:needs-human-decision"})
        failed["reason"] = "pr #81 could not move to ai:needs-human-decision"
        append(repo, tick, decision, failed)
    decision = row("escalate", stage="review", number=81, ts=3, dispatch_id="")
    decision["reason"] = "dispatch setup failed"
    append(repo, "tick-003.jsonl", decision,
           row("notify_terminal_label", stage="review", number=81, ts=3, dispatch_id="",
               details={"entity": "pr", "label": "ai:needs-human-decision"}))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert [(e["event"], e["ts"]) for e in events] == [("attention", 1), ("terminal", 3)]
    assert events[0]["message"] == (
        "needs attention: terminal label not applied: pr #81 could not move to ai:needs-human-decision")
    assert events[1]["details"]["reason"] == "dispatch setup failed"


@pytest.mark.parametrize("label", ["ai:needs-human-decision", "ai:ready-for-human", "ai:max-iterations"])
def test_events_unconfirmed_terminal_episode_survives_resume_and_ends_on_recovery(consumer, label):
    repo, _ = consumer
    cursor = mark(consumer)
    unconfirmed = row("label_convergence_unverified", stage="review", number=81,
                      dispatch_id="", details={"target_label": label})
    unconfirmed["reason"] = "mutation succeeded; verification read failed"
    append(repo, "tick-001.jsonl", unconfirmed)
    plain = run_events(consumer, "--json")
    first = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert plain.returncode == first.returncode == 0, (plain.stderr, first.stderr)
    events = [json.loads(line) for line in first.stdout.splitlines()]
    assert [e["event"] for e in events] == ["attention"]
    assert [json.loads(line) for line in plain.stdout.splitlines()] == events
    assert events[0]["details"]["reason"] == f"{label}: {unconfirmed['reason']}"
    assert "terminal label not confirmed" in events[0]["message"]

    append(repo, "tick-002.jsonl", dict(unconfirmed, ts=2))
    repeated = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert repeated.returncode == 0 and repeated.stdout == "", repeated.stderr
    append(repo, "tick-003.jsonl",
           row("notify_terminal_label", stage="review", number=81, ts=3,
               dispatch_id="", details={"entity": "pr", "label": label}),
           dict(unconfirmed, ts=4))
    recovered = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert recovered.returncode == 0, recovered.stderr
    assert [(e["event"], e["ts"]) for e in map(json.loads, recovered.stdout.splitlines())] == [
        ("terminal", 3), ("attention", 4),
    ]


@pytest.mark.parametrize("label", [None, "", "ai:reviewing", "ai:parked", [], {}])
def test_events_unconfirmed_nonterminal_transition_does_not_become_a_milestone(consumer, label):
    repo, _ = consumer
    cursor = mark(consumer)
    append(repo, "tick-001.jsonl", row("label_convergence_unverified", stage="review", number=81,
                                     details={"target_label": label}))
    result = run_events(consumer, "--milestones", "--cursor", cursor, "--json")
    assert result.returncode == 0 and result.stdout == "", result.stderr


def test_events_coalesces_repeated_cooldowns_but_keeps_changed_deadlines_and_attempts(consumer):
    repo, _ = consumer
    append(repo, "tick-001.jsonl",
        row("cooldown_skip", number=27, stage="implement", details={"cooldown_until": 10}),
        row("launch", number=98, stage="review"),
        row("cooldown_skip", number=27, stage="implement", ts=2, details={"cooldown_until": 10}),
        row("cooldown_skip", number=27, stage="implement", ts=3, details={"cooldown_until": 20}),
        row("launch", number=27, stage="implement", ts=4, dispatch_id="new-attempt"),
        row("cooldown_skip", number=27, stage="implement", ts=5, details={"cooldown_until": 20}))
    result = run_events(consumer, "--json", "#27")
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert [e["event"] for e in events] == ["cooldown", "cooldown", "launch", "cooldown"]


@pytest.mark.parametrize("action, kind", [
    ("tick_crash", "crash"), ("startup_probe_failed", "startup_failure"),
    ("loop_quiescent_stop", "stopped"),
])
def test_events_preserves_pipeline_occurrences_across_successful_restarts(consumer, action, kind):
    repo, _ = consumer
    first = row(action, ts=1, dispatch_id="")
    first.update(error_type="ValueError", error_message="first failure")
    last = row(action, ts=4, dispatch_id="")
    last.update(error_type="OSError", error_message="later failure")
    append(repo, "tick-001.jsonl", first)
    append(repo, "tick-002.jsonl", row("launch", stage="implement", number=27, ts=2),
           row("tick_complete", ts=3, dispatch_id=""))
    append(repo, "tick-003.jsonl", last)
    result = run_events(consumer, "--json", "#27")
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert [event["event"] for event in events] == [kind, "launch", kind]
    assert len({event["id"] for event in events}) == 3


def test_events_follow_delivers_new_crash_after_successful_restart_once(consumer):
    repo, _ = consumer
    first = row("tick_crash", ts=1, dispatch_id="")
    first.update(error_type="ValueError", error_message="first failure")
    append(repo, "tick-001.jsonl", first)
    with following(consumer) as lines:
        initial = json.loads(lines.get(timeout=10))
        assert initial["event"] == "crash"
        append(repo, "tick-002.jsonl", row("launch", stage="implement", number=27, ts=2),
               row("tick_complete", ts=3, dispatch_id=""))
        assert json.loads(lines.get(timeout=10))["event"] == "launch"
        last = row("tick_crash", ts=4, dispatch_id="")
        last.update(error_type="OSError", error_message="later failure")
        append(repo, "tick-003.jsonl", last)
        later = json.loads(lines.get(timeout=10))
        assert later["event"] == "crash"
        assert later["id"] != initial["id"]
        with pytest.raises(queue.Empty):
            lines.get(timeout=1.2)


@pytest.mark.parametrize("entity", [[], {}, None, True, 27, "pipeline", ""])
def test_events_skips_malformed_terminal_entity_between_valid_records(consumer, entity):
    repo, _ = consumer
    append(repo, "tick-001.jsonl", row("launch", stage="review", number=27, ts=1),
           row("notify_terminal_label", stage="review", number=27, ts=2,
               details={"entity": entity, "label": "ai:ready-for-human"}),
           row("launch", stage="review", number=28, ts=3))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert [(event["event"], event["number"]) for event in events] == [("launch", 27), ("launch", 28)]
    assert "malformed record skipped" in result.stderr


def test_events_rejects_terminal_transition_without_item_identity(consumer):
    repo, _ = consumer
    append(repo, "tick-001.jsonl", row("notify_terminal_label", stage="review",
           details={"entity": "pr", "label": "ai:ready-for-human"}),
           row("launch", stage="review", number=27, ts=2))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    assert [json.loads(line)["event"] for line in result.stdout.splitlines()] == ["launch"]
    assert "malformed record skipped" in result.stderr


def test_unnumbered_stalls_and_launches_never_become_pipeline_events(consumer, monkeypatch):
    import tick

    repo, _ = consumer
    logs = repo / ".claude/worktrees/.tick-log"
    monkeypatch.setattr(tick, "TICK_LOG_DIR", str(logs))
    monkeypatch.setattr(tick, "_emit_operator_notification", lambda **kwargs: None)
    for stage in ("implement", "review", "fix"):
        tick._report_engine_stalled(marker={"stage": stage}, age=300,
                                    source="start_time", identity="matched")
    stalls, = logs.glob("tick-*.jsonl")
    assert [json.loads(line)["pr"] for line in stalls.read_text().splitlines()] == [None] * 3
    launches = append(repo, "tick-launches.jsonl",
                      {"ts": 1, "stage": "implement", "action": "launch"},
                      row("launch", stage="review"), row("launch", stage="fix"))
    other = append(repo, "tick-other.jsonl", row("engine_result_summary", stage="fix"),
                   row("cooldown_skip", stage="review"), row("transient_revert", stage="implement"),
                   row("kill_failed", stage="review"))
    append(repo, "tick-valid.jsonl", row("startup_failed", ts=2), row("tick_crash", ts=3),
           row("loop_target_stop", ts=4), row("launch", number=7, stage="implement", ts=5))
    for target in ([], ["pr:44"], ["#56"]):
        result = run_events(consumer, "--json", *target)
        assert result.returncode == 0
        health = json.loads(result.stderr)
        assert health["incomplete_logs"] == sorted([stalls.name, launches.name, other.name])
        assert health["status"] == "degraded" and not health["history_complete"]
        batch = list(map(json.loads, result.stdout.splitlines()))
        assert [e["event"] for e in batch] == [
            "startup_failure", "crash", "stopped", *([] if target else ["launch"]),
        ]
        assert all(e["number"] is None if e["entity"] == "pipeline" else e["number"] > 0
                   for e in batch)


def test_events_follow_continues_after_malformed_terminal_records(consumer):
    repo, env = consumer
    append(repo, "tick-001.jsonl", row("launch", stage="review", number=27))
    with following(consumer) as lines:
        assert json.loads(lines.get(timeout=10))["number"] == 27
        append(repo, "tick-001.jsonl",
               row("notify_terminal_label", stage="review", number=27, ts=2,
                   details={"entity": [], "label": "ai:ready-for-human"}),
               row("notify_terminal_label", stage="review", number=27, ts=3,
                   details={"entity": {}, "label": "ai:ready-for-human"}),
               row("launch", stage="review", number=28, ts=4))
        assert json.loads(lines.get(timeout=10))["number"] == 28
        with pytest.raises(queue.Empty):
            lines.get(timeout=1.2)
    assert not Path(env["EVENT_TEST_CALLS"]).exists()


def test_events_warns_about_malformed_and_partial_data_but_reads_valid_records(consumer):
    repo, _ = consumer
    path = append(repo, "tick-001.jsonl", row("launch", number=27, stage="implement"))
    with path.open("ab") as stream:
        stream.write(b'not json\n[]\n{"action": "launch", "ts": false}\n{"incomplete":')
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    assert len(result.stdout.splitlines()) == 1
    assert "malformed" in result.stderr.lower()
    assert "partial" in result.stderr.lower()


def test_events_follow_reads_post_tick_partial_rotation_and_late_linkage(consumer):
    repo, env = consumer
    path = append(repo, "tick-001.jsonl", row("launch", number=27, stage="implement"),
                  row("tick_complete"))
    with following(consumer, "#27") as lines:
        first = json.loads(lines.get(timeout=10))
        assert first["event"] == "launch"
        partial = json.dumps(row("engine_stalled", number=27, stage="implement", ts=2)).encode()
        with path.open("ab") as stream:
            stream.write(partial[:20])
        with pytest.raises(queue.Empty):
            lines.get(timeout=1.2)
        with path.open("ab") as stream:
            stream.write(partial[20:] + b"\n")
        assert json.loads(lines.get(timeout=10))["event"] == "stalled"
        append(repo, "tick-002.jsonl", row("launch", number=99, stage="review", ts=4))
        with pytest.raises(queue.Empty):
            lines.get(timeout=1.2)
        # Linkage can arrive after the PR's first event; retain it for issue filters.
        append(repo, "tick-003.jsonl", row("pr_handoff", number=27, stage="implement", ts=3,
               details={"issue_number": 27, "pr_number": 99, "created": True}))
        events = [json.loads(lines.get(timeout=10)), json.loads(lines.get(timeout=10))]
        assert {e["event"] for e in events} == {"pr_handoff", "launch"}
        path.unlink()
        append(repo, "tick-004.jsonl", row("launch", number=27, stage="implement", ts=5, dispatch_id="d2"))
        assert json.loads(lines.get(timeout=10))["dispatch_id"] == "d2"
        before = snapshot(repo)
        with pytest.raises(queue.Empty):
            lines.get(timeout=1.2)
        assert snapshot(repo) == before
    assert not Path(env["EVENT_TEST_CALLS"]).exists()


def test_events_uses_common_checkout_when_run_from_linked_worktree(consumer, tmp_path):
    repo, env = consumer
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "--allow-empty", "-qm", "baseline"], check=True)
    linked = tmp_path / "linked"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", str(linked)], check=True, capture_output=True)
    append(repo, "tick-001.jsonl", row("launch", number=27, stage="implement"))
    result = run_events((linked, env), "--json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["number"] == 27
    assert not (linked / ".claude").exists()


@pytest.mark.parametrize("target", ["27", "#0", "pr:no", "--unexpected"])
def test_events_rejects_invalid_targets(consumer, target):
    result = run_events(consumer, target)
    assert result.returncode == 2


def test_events_preserves_record_order_when_timestamps_share_a_second(consumer):
    repo, _ = consumer
    entries = [row("launch", stage="implement", number=n, dispatch_id=f"d{n}") for n in range(1, 9)]
    for entry in entries:
        entry["reason"] = "ignored verbose detail " * 20
    append(repo, "tick-001.jsonl", *entries)
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    assert [json.loads(line)["number"] for line in result.stdout.splitlines()] == list(range(1, 9))


def test_events_reports_missing_history_without_creating_directories(consumer):
    repo, _ = consumer
    result = run_events(consumer, "--json")
    assert result.returncode == 0
    assert result.stdout == ""
    assert "no retained tick logs" in result.stderr.lower()
    assert not (repo / ".claude").exists()
    health = json.loads(result.stderr)
    assert health["schema_version"] == 1 and health["record_type"] == "reader_health"
    assert "event" not in health and "id" not in health
    assert health["status"] == "absent" and not health["history_complete"]
    assert health["oldest_retained_at"] is health["read_failure"] is None
    assert health["last_successful_poll_at"] == health["observed_at"] > 0


def test_json_health_covers_non_events_and_filtered_records(consumer):
    repo, _ = consumer
    path = append(repo, "tick-001.jsonl", row("tick_scope_requested", ts=11),
                  row("launch", number=27, stage="implement", ts=14))
    result = run_events(consumer, "--json", "pr:7")
    assert result.returncode == 0 and result.stdout == ""
    health = json.loads(result.stderr)
    assert health["status"] == "ok" and health["history_complete"]
    assert health["repo"] == "example/consumer" and health["oldest_retained_at"] == 11
    assert health["read_failure"] is None
    with path.open("ab") as stream:
        stream.write(b'bad record\n{"ts":')
    result = run_events(consumer, "--json")
    assert result.returncode == 0
    assert json.loads(result.stdout)["event"] == "launch"
    health = json.loads(result.stderr)
    assert health["status"] == "degraded" and not health["history_complete"]
    assert health["incomplete_logs"] == health["pending_logs"] == [path.name]
    assert health["oldest_retained_at"] == 11
    assert "bad record" not in result.stderr


@pytest.mark.parametrize("reader", ["scope", "events"])
def test_both_readers_report_ambiguous_and_invalid_internal_records(consumer, reader):
    repo, _ = consumer
    first = append(repo, "tick-001.jsonl", row("tick_crash", ts=100))
    append(repo, "tick-002.jsonl", row("tick_complete", ts=101, details={
        "tick_state": {"status": "FAILED"}, "reconcile_ok": False, "total_entries": 0,
    }))
    damaged = [
        '{"tick_state":{"status":"FAILED","status":"ok"}}',
        '{"tick_state":{},"tick_state":{"status":"ok"}}',
        '{"tick_state":{"status":"ok"},"total_entries":NaN}',
        '{"tick_state":{"status":"ok"},"unused":[{"value":-Infinity}]}',
        '{"tick_state":{"status":"ok"},"unused":1e400}',
        '{"tick_state":{"status":"ok"},"total_entries":[]}',
        '{"tick_state":{"status":"ok"},"total_entries":true}',
        '{"tick_state":{"status":"ok"},"total_entries":1,"launched":1,"skipped":1}',
        '{"tick_state":{"status":"ok"},"reconcile_ok":[]}',
        '{"tick_state":{"status":"ok"},"reconcile_ok":false}',
        '{"tick_state":{"status":"ok"},"reconcile_ok":1}',
        '{"tick_state":{"status":"ok"},"launched":-1}',
        '{"tick_state":{"status":"ok","queue":false}}',
        '{"tick_state":{"status":"ok"},"cadence":{"stop":"false"}}',
        '[]',
    ]
    names = []
    for i, details in enumerate(damaged):
        name = f"tick-bad-{i:02d}.jsonl"
        names.append(name)
        first.with_name(name).write_text(
            '{"action":"tick_complete","ts":110,"details":' + details + '}\n'
        )
    names.append("tick-bad-header.jsonl")
    append(repo, names[-1], {"action": "tick_complete", "ts": 111, "reason": [],
                             "details": {"tick_state": {"status": "ok"}}})
    append(repo, "tick-last.jsonl",
           row("target_scope_resolved", stage="all", ts=115,
               details={"target": "pr:7", "scope": ["pr:7"]}),
           row("tick_complete", ts=120, details={"tick_state": {"status": "PARTIAL"}}))
    if reader == "events":
        result = run_events(consumer, "--json")
        assert result.returncode == 0 and json.loads(result.stdout)["event"] == "crash"
        health = json.loads(result.stderr)
        assert health["incomplete_logs"] == names
        assert health["status"] == "degraded" and not health["history_complete"]
        return
    scope = json.loads(subprocess.check_output([
        sys.executable, str(ROOT / "skills/tick/lib/pipeline.py"), "dispatch-scope",
        "--log-dir", str(first.parent), "--json",
    ], cwd=repo))
    assert scope["last_successful_tick_completion_at"] is scope["success_source_log"] is None
    assert scope["source_health"]["malformed_records"] == dict.fromkeys(names, 1)
    assert not scope["coverage"]["complete"]
    assert scope["tick_state"]["status"] == "PARTIAL"


@pytest.mark.parametrize("in_flight,queued,quiescent,valid", [
    ("1", "true", "true", False),
    ("1", "false", "unknown", False),
    ("0", "true", "true", False),
    ("0", "false", "false", False),
    ("unknown", "true", "false", False),
    ("0", "unknown", "true", False),
    (None, "true", "true", False),
    ("1", None, "true", False),
    ("unknown", None, "false", False),
    ("1", "true", "false", True),
    ("0", "false", "true", True),
    ("unknown", "true", "unknown", True),
    ("1", "unknown", "unknown", True),
    (None, "false", "true", True),
    ("0", None, "unknown", True),
    ("1", "true", None, True),
    (None, None, None, True),
])
def test_both_readers_check_quiescence_before_crediting_recovery(
    consumer, in_flight, queued, quiescent, valid,
):
    state = {"status": "ok", "in_flight": in_flight, "queue": queued, "quiescent": quiescent}
    recorded = {key: value for key, value in state.items() if value is not None}
    assert_summary_recovery(consumer, {"tick_state": recorded}, valid)


@pytest.mark.parametrize("workers,omitted", [
    pytest.param(0, ("queue", "quiescent"), id="quiet-stop-without-queue"),
    pytest.param(1, ("in_flight",), id="worker-count-omitted"),
])
def test_both_readers_preserve_older_scheduler_evidence(consumer, workers, omitted):
    """Omission from a valid record must not turn a recovery into an unknown."""
    import pipeline

    state = pipeline.derive_tick_state(
        status="ok", in_flight_count=workers, has_actionable_queue=False,
    )
    decision = pipeline.compute_next_wake(
        in_flight_count=workers, has_actionable_queue=False,
        is_quiescent=state.quiescent == "true",
        consecutive_quiescent_ticks=pipeline.LOOP_QUIESCENT_STOP_AFTER,
    )
    assert decision.stop == (workers == 0) and decision.next_wake_seconds > 0
    recorded = {key: value for key, value in asdict(state).items() if key not in omitted}
    assert_summary_recovery(consumer, {"tick_state": recorded, "cadence": asdict(decision)}, True)


@pytest.mark.parametrize("workers,queued", [(1, False), (0, True)])
def test_both_readers_check_stop_against_controller_retry(consumer, workers, queued):
    import pipeline

    state = pipeline.derive_tick_state(
        status="ok", in_flight_count=workers, has_actionable_queue=queued, held_count=0,
    )
    decision = pipeline.compute_next_wake(
        in_flight_count=workers, has_actionable_queue=queued, is_quiescent=state.quiescent == "true",
    )
    assert not decision.stop and decision.next_wake_seconds > 0
    details = {"tick_state": asdict(state), "cadence": asdict(decision)}
    details["cadence"]["stop"] = True
    assert_summary_recovery(consumer, details, False)


@pytest.mark.parametrize("state,cadence,valid", [
    ({"queue": "true"}, {"stop": True, "next_wake_seconds": 0}, False),
    ({"queue": "true"}, {"stop": True}, False),
    ({"in_flight": "0", "quiescent": "false"}, {"stop": True}, False),
    ({"in_flight": "1"}, {"stop": True, "next_wake_seconds": 270}, False),
    ({"quiescent": "false"}, {"stop": True, "next_wake_seconds": 270}, False),
    ({"quiescent": "true"}, {"stop": True, "next_wake_seconds": 900}, True),
    ({"in_flight": "1"}, {"stop": True}, True),
    ({"quiescent": "false"}, {"stop": True, "next_wake_seconds": 0}, True),
    ({"queue": "true"}, {"next_wake_seconds": 270}, True),
    ({"in_flight": "unknown", "queue": "false", "quiescent": "unknown"}, {"stop": True}, False),
    ({"in_flight": "1", "queue": "unknown"}, {"stop": True}, False),
    ({"quiescent": "unknown"}, {"stop": True}, False),
    ({"in_flight": "unknown"}, {"stop": False, "next_wake_seconds": 270}, True),
    ({"queue": "unknown"}, {}, True),
    ({}, {"stop": True}, True),
    # A terminal target can stop with unrelated engines in flight.
    ({"in_flight": "1", "queue": "false", "quiescent": "false"},
     {"stop": True, "next_wake_seconds": 0, "reason": "pr:7 terminal → stop"}, True),
])
def test_both_readers_check_stop_before_crediting_recovery(consumer, state, cadence, valid):
    details = {"tick_state": {"status": "ok", **state}, "cadence": cadence}
    assert_summary_recovery(consumer, details, valid)


def test_invalid_optional_observations_keep_events_with_incomplete_health(consumer):
    repo, _ = consumer
    append(repo, "tick-a.jsonl", row("engine_result_summary", stage="review", number=27,
           details={"duration_ms": 42, "usage": {"reported_cost": {"unit": "USD", "amount": float("nan")}}}))
    append(repo, "tick-b.jsonl", row("launch", stage="review", number=28,
           details={"model": [], "effort": "high"}))
    result = run_events(consumer, "--json")
    summary, launch = map(json.loads, result.stdout.splitlines())
    assert summary["details"]["reported_cost"] is None and summary["details"]["duration_ms"] == 42
    assert launch["details"] == {"model": None, "effort": "high"}
    assert json.loads(result.stderr)["incomplete_logs"] == ["tick-a.jsonl", "tick-b.jsonl"]


def test_optional_attention_entity_keeps_legacy_stage_fallback(consumer):
    repo, _ = consumer
    append(repo, "tick-001.jsonl",
           row("kill_failed", number=27, stage="review", details={"entity": None}))
    text = run_events(consumer)
    assert "pr #27 needs attention: engine termination failed" in text.stdout
    event = json.loads(run_events(consumer, "--json").stdout)
    assert (event["event"], event["entity"]) == ("attention", "pr")


def test_event_health_survives_unhashable_attention_identity(consumer):
    repo, _ = consumer
    path = append(repo, "tick-001.jsonl",
                  row("kill_failed", number=27, stage="review", details={"entity": []}),
                  row("launch", number=27, stage="review", ts=9))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["event"] == "launch"
    assert json.loads(result.stderr)["incomplete_logs"] == [path.name]


def test_event_health_marks_failed_directory_enumeration(consumer):
    repo, _ = consumer
    root = repo / ".claude/worktrees"
    root.mkdir(parents=True)
    (root / ".tick-log").touch()
    result = run_events(consumer, "--json")
    assert result.returncode == 1 and result.stdout == ""
    assert json.loads(result.stderr)["read_failure"] == {
        "source_log": None, "error": "NotADirectoryError",
    }


def test_dangling_log_directory_is_unreadable_in_both_readers(consumer):
    repo, _ = consumer
    logs = repo / ".claude/worktrees/.tick-log"
    logs.parent.mkdir(parents=True)
    logs.symlink_to("missing")
    result = run_events(consumer, "--json")
    scope = json.loads(subprocess.check_output([
        sys.executable, str(ROOT / "skills/tick/lib/pipeline.py"), "dispatch-scope",
        "--log-dir", str(logs), "--json",
    ], cwd=repo))
    assert json.loads(result.stderr)["status"] == scope["source_health"]["status"] == "unreadable"
    assert result.returncode == 1 and not result.stdout
    assert scope["coverage"]["retained_logs"] is None


def test_empty_and_disappearing_logs_do_not_certify_a_complete_window(consumer, monkeypatch, capsys):
    repo, _ = consumer
    first = append(repo, "tick-001.jsonl", row("tick_complete", ts=5))
    empty = append(repo, "tick-002.jsonl")
    vanished = append(repo, "tick-003.jsonl", row("launch", number=27))
    original = Path.open

    def prune(path, *args, **kwargs):
        if path == vanished:
            path.unlink()
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", prune)
    monkeypatch.setattr(sys, "argv", ["events", "--repo", "example/consumer",
                                      "--log-dir", str(first.parent), "--json"])
    assert events.main() == 0
    output = capsys.readouterr()
    assert output.out == ""
    health = json.loads(output.err)
    assert health["status"] == "degraded" and not health["history_complete"]
    assert health["oldest_retained_at"] == 5
    assert health["incomplete_logs"] == [vanished.name]
    assert health["pending_logs"] == [empty.name]


@pytest.mark.parametrize("milestones", [False, True])
def test_json_follow_keeps_positions_while_a_log_link_is_dangling(
    consumer, monkeypatch, capsys, milestones,
):
    repo, _ = consumer
    log = append(repo, "tick-a.jsonl", row("launch", number=27))
    backing = append(repo, "backing", row("loop_target_stop", ts=2) if milestones
                     else row("launch", number=28, ts=2))
    moved = backing.with_name("moved")
    cursor = None

    def replace_log():
        link = backing.with_name("link")
        link.symlink_to(backing.name)
        link.replace(log)

    def restore():
        if milestones:
            assert cursor.read_bytes() == saved
        moved.rename(backing)
        append(repo, backing.name, row("launch", number=29, ts=3))

    if milestones:
        replace_log()
        cursor = Path(mark(consumer))
        saved = cursor.read_bytes()
        backing.rename(moved)
        steps = [restore]
    else:
        steps = [replace_log, lambda: backing.rename(moved), restore]

    batch, polls = follow_polls(log, steps, cursor, monkeypatch, capsys)
    failed, recovered = polls[-2:]
    assert failed["read_failure"] == {"source_log": log.name, "error": "FileNotFoundError"}
    assert failed["last_successful_poll_at"] == (None if milestones else polls[-3]["observed_at"])
    assert recovered["read_failure"] is None
    assert [event["number"] for event in batch] == ([29] if milestones else [27, 28, 29])


@pytest.mark.parametrize("milestones,replace_earlier", [(False, False), (True, False), (True, True)])
def test_follow_keeps_renamed_predecessor_when_rotation_races_open(
    consumer, monkeypatch, capsys, milestones, replace_earlier,
):
    repo, _ = consumer
    log = append(repo, "tick-a.jsonl", row("loop_target_stop") if milestones
                 else row("launch", number=27))
    # Replacing an already visited file keeps the directory listing identical.
    destination = append(repo, "tick-0.jsonl") if replace_earlier else log.with_name("tick-c.jsonl")
    cursor = Path(mark(consumer)) if milestones else None
    replacement = append(repo, "replacement", row("launch", number=29, ts=3))
    original = Path.open

    def rotate_before_open(path, *args, **kwargs):
        if path == log and replacement.exists():
            log.replace(destination)
            replacement.replace(log)
        return original(path, *args, **kwargs)

    def arm_rotation():
        monkeypatch.setattr(Path, "open", rotate_before_open)

    if milestones:
        arm_rotation()  # The saved stop must stay consumed through the first scan.
        steps = [lambda: append(repo, log.name, row("loop_only_stop", ts=4))]
    else:
        # Deliver generation one before its rename. Resetting it to zero replays 28.
        second = append(repo, "second", row("launch", number=28, ts=2))
        steps = [lambda: second.replace(log), arm_rotation, lambda: None]
    batch, _ = follow_polls(log, steps, cursor, monkeypatch, capsys)
    assert [event["ts"] for event in batch] == ([3, 4] if milestones else [1, 2, 3])
    assert [event["number"] for event in batch] == ([29, None] if milestones else [27, 28, 29])


def test_events_reports_unreadable_log_instead_of_empty_success(consumer):
    repo, _ = consumer
    path = repo / ".claude/worktrees/.tick-log/tick-bad.jsonl"
    path.mkdir(parents=True)  # A portable unreadable-as-file fixture, even under root.
    result = run_events(consumer, "--json")
    assert result.returncode == 1
    assert "unavailable" in result.stderr
    health = json.loads(result.stderr)
    assert health["status"] == "unreadable" and not health["history_complete"]
    assert health["last_successful_poll_at"] is None
    assert health["read_failure"] == {"source_log": path.name, "error": "IsADirectoryError"}
    text = run_events(consumer)
    assert text.returncode == 1 and "events: history unavailable:" in text.stderr
    assert "reader_health" not in text.stderr


def test_json_follow_emits_idle_health_and_recovers_without_replaying(consumer):
    repo, _ = consumer
    path = append(repo, "tick-001.jsonl", row("tick_complete", ts=20))
    health = queue.Queue()
    with following(consumer, health=health) as events:
        first = json.loads(health.get(timeout=10))
        idle = json.loads(health.get(timeout=10))
        assert first["status"] == idle["status"] == "ok"
        assert first["last_successful_poll_at"] < idle["last_successful_poll_at"]
        assert events.empty()

        broken = path.with_name("tick-002.jsonl")
        broken.mkdir()
        append(repo, path.name, row("launch", stage="review", number=17, ts=21))
        failed = json.loads(health.get(timeout=10))
        assert failed["status"] == "unreadable"
        assert failed["read_failure"]["source_log"] == broken.name
        assert failed["last_successful_poll_at"] == idle["last_successful_poll_at"]
        assert failed["oldest_retained_at"] is None
        assert events.empty()
        broken.rmdir()
        recovered = json.loads(health.get(timeout=10))
        assert recovered["status"] == "ok" and recovered["read_failure"] is None
        assert recovered["last_successful_poll_at"] > failed["observed_at"]
        assert recovered["oldest_retained_at"] == 20
        assert json.loads(events.get(timeout=10))["number"] == 17
        assert json.loads(health.get(timeout=10))["status"] == "ok"
        assert events.empty()


@pytest.mark.parametrize("already_delivered", [False, True], ids=["lost", "replayed"])
def test_failed_poll_between_replacement_and_rename_preserves_generation(consumer, already_delivered):
    repo, _ = consumer
    a = append(repo, "tick-a.jsonl", row("launch", stage="review", number=27, ts=1))
    reader = events.EventReader(a.parent, "example/consumer")
    delivered = reader.poll()
    second = row("launch", stage="review", number=28, ts=2)
    if already_delivered:
        append(repo, "replacement", second).replace(a)
        delivered.extend(reader.poll())  # A generation above zero must survive the rename.
    else:
        a.write_text(json.dumps(second) + "\n")  # Same inode, new bytes at a consumed offset.
    a.rename(a.with_name("tick-c.jsonl"))
    append(repo, a.name, row("launch", stage="review", number=29, ts=3))
    broken = a.with_name("tick-b.jsonl")
    broken.mkdir()
    with pytest.raises(OSError, match=broken.name):
        reader.poll()
    broken.rmdir()
    delivered.extend(reader.poll())
    assert [event["number"] for event in delivered] == [27, 28, 29]
    assert len({event["id"] for event in delivered}) == 3
    assert reader.poll() == []


def test_repeated_failed_polls_keep_only_the_last_successful_window(consumer, tmp_path):
    repo, _ = consumer
    path = append(repo, "tick-a.jsonl", row("launch", number=27))
    reader = events.EventReader(path.parent, "example/consumer")
    reader.poll()
    saved = tmp_path / "position"
    reader.save(saved)
    before = saved.read_bytes()
    append(repo, path.name, row("launch", number=28))
    broken = path.with_name("tick-z.jsonl")
    broken.mkdir()
    for n in range(5):
        rotating = append(repo, f"tick-b{n}.jsonl", row("launch", number=n + 1))
        with rotating.open("a") as stream:
            stream.write("bad\n")
        with pytest.raises(OSError):
            reader.poll()
        rotating.unlink()
    reader.save(saved)
    assert saved.read_bytes() == before
    assert len(reader.warnings) == 1  # Do not retain warnings for pruned files either.
    broken.rmdir()
    assert [event["number"] for event in reader.poll()] == [28]


def test_events_skips_oversized_and_unsafe_records_without_leaking_payloads(consumer):
    repo, _ = consumer
    path = append(repo, "tick-001.jsonl")
    path.write_bytes(b"x" * (1024 * 1024 + 100) + b"\n")
    append(repo, path.name, row("startup_context", details={"token": "SECRET"}),
           row("engine_result_summary", stage="fix", number=3, details={
               "result_excerpt": "SECRET", "duration_ms": True,
               "usage": {"reported_cost": {"amount": float("nan"), "unit": "USD"}}}),
           row("launch", stage="fix", number=3, details={"model": "model\n\x1b[31m"}))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(events) == 2
    assert events[0]["details"]["reported_cost"] is None
    assert events[0]["details"]["duration_ms"] is None
    assert "SECRET" not in result.stdout
    assert "\n" not in events[1]["details"]["model"]
    assert "\x1b" not in events[1]["details"]["model"]
    assert "oversized" in result.stderr


def test_snapshot_health_after_rotation_reuses_expired_inode(consumer, tmp_path, capsys):
    import pipeline

    repo, _ = consumer
    logs = repo / ".claude/worktrees/.tick-log"
    for i in range(51):
        with patch.object(pipeline.time, "time", return_value=1798050000 + i):
            path = pipeline.open_tick_log(str(logs))
        pipeline.append_tick_entry(path, row("launch", number=1) if i == 0
                                   else row("startup_probe", ts=i + 1))
    live = events.EventReader(logs, "example/consumer", snapshots=True)
    old_event, = live.poll()

    # Hold the inode outside the log window so reuse is independent of the allocator.
    oldest = min(logs.iterdir())
    held = tmp_path / "held"
    held.hardlink_to(oldest)
    with patch.object(pipeline.time, "time", return_value=1798050051):
        new = Path(pipeline.open_tick_log(str(logs)))
    assert not oldest.exists() and len(list(logs.iterdir())) == 51
    held.replace(new)
    new.write_text(json.dumps(row("kill_failed", stage="review", number=52, ts=52)) + "\n")

    for reader in (live, events.EventReader(logs, "example/consumer", snapshots=True)):
        reader.notices = []
        alarm, = reader.poll()
        reader.report_health()
        health = json.loads(capsys.readouterr().err)
        assert health["status"] == "ok" and health["history_complete"]
        assert health["oldest_retained_at"] == 2
        assert health["incomplete_logs"] == health["notices"] == []
        assert (alarm["event"], alarm["number"]) == ("attention", 52)
        if reader is live:
            assert alarm["id"] != old_event["id"]


@pytest.mark.parametrize("resume", [False, True])
def test_reused_inode_delivers_once_across_empty_log_rename_and_resume(
    consumer, monkeypatch, capsys, resume,
):
    repo, _ = consumer
    old = append(repo, "tick-001.jsonl", row("launch", number=1))
    new = old.with_name("tick-002.jsonl")
    renamed = old.with_name("tick-003.jsonl")

    def rotate():
        old.rename(new)
        new.write_bytes(b"")

    cursor = mark(consumer) if resume else None
    steps = [lambda: append(repo, new.name, row("launch", number=2, ts=2)),
             lambda: new.rename(renamed)]
    if resume:
        rotate()
    else:
        steps.insert(0, rotate)

    batch, polls = follow_polls(old, steps, cursor, monkeypatch, capsys)
    assert [event["number"] for event in batch] == ([2] if resume else [1, 2])
    assert [p["status"] for p in polls[-3:]] == ["pending", "ok", "ok"]
    assert all(not p["incomplete_logs"] for p in polls)
    if resume:
        again = run_events(consumer, "--json", "--milestones", "--cursor", cursor)
        assert again.returncode == 0 and not again.stdout
        assert json.loads(again.stderr)["status"] == "ok"


@pytest.mark.parametrize("resume", [False, True])
def test_rename_over_retained_log_warns_without_replaying_source(
    consumer, monkeypatch, capsys, resume,
):
    repo, _ = consumer
    source = append(repo, "tick-a.jsonl", row("launch", number=1))
    destination = append(repo, "tick-b.jsonl", row("kill_failed", stage="review", number=2, ts=2))
    cursor = mark(consumer) if resume else None
    steps = [lambda: append(repo, destination.name, row("launch", number=3, ts=3)), lambda: None]
    if resume:
        source.replace(destination)
    else:
        steps.insert(0, lambda: source.replace(destination))

    batch, polls = follow_polls(source, steps, cursor, monkeypatch, capsys)
    expected = [] if resume else [("launch", 1), ("attention", 2)]
    assert [(e["event"], e["number"]) for e in batch] == expected + [("launch", 3)]
    replaced, appended, idle = polls[-3:]
    for health in (replaced, appended, idle):
        assert health["status"] == "degraded" and not health["history_complete"]
        assert health["incomplete_logs"] == [destination.name]
    assert any(f"{destination.name} was replaced" in notice for notice in replaced["notices"])
    assert appended["notices"] == idle["notices"] == []
    if resume:
        again = run_events(consumer, "--json", "--milestones", "--cursor", cursor)
        assert again.returncode == 0 and not again.stdout
        assert json.loads(again.stderr)["incomplete_logs"] == [destination.name]


@pytest.mark.parametrize("reuse", [False, True])
def test_rename_checks_whether_the_displaced_history_survived(
    consumer, monkeypatch, capsys, reuse,
):
    repo, _ = consumer
    source = append(repo, "tick-a.jsonl", row("launch", number=1))
    destination = append(repo, "tick-b.jsonl", row("kill_failed", stage="review", number=2, ts=2))
    moved = destination.with_name("tick-c.jsonl")

    def rotate():
        destination.rename(moved)
        source.rename(destination)
        append(repo, source.name, row("launch", number=3, ts=3))
        if reuse:
            moved.write_text(json.dumps(row("launch", number=4, ts=4)) + "\n")

    batch, polls = follow_polls(source, [rotate], None, monkeypatch, capsys)
    assert [e["number"] for e in batch] == ([1, 2, 3, 4] if reuse else [1, 2, 3])
    assert polls[-1]["incomplete_logs"] == ([destination.name] if reuse else [])
    assert polls[-1]["status"] == ("degraded" if reuse else "ok")


def test_events_follow_survives_replacement_and_restart_replays_retained_history(consumer):
    repo, _ = consumer
    path = append(repo, "tick-001.jsonl", row("launch", number=27, stage="implement"))
    with following(consumer) as lines:
        assert json.loads(lines.get(timeout=10))["number"] == 27
        replacement = path.with_suffix(".new")
        replacement.write_text(json.dumps(row("launch", number=28, stage="implement", dispatch_id="d2")) + "\n")
        replacement.replace(path)
        second = json.loads(lines.get(timeout=10))
        assert second["number"] == 28
        with pytest.raises(queue.Empty):
            lines.get(timeout=1.2)
    result = run_events(consumer, "--json")
    assert json.loads(result.stdout)["number"] == 28


def test_events_suppresses_replayed_attempt_observations_across_ticks(consumer):
    repo, _ = consumer
    for n in range(1, 3):
        append(repo, f"tick-00{n}.jsonl",
               row("engine_result_summary", stage="implement", number=27, ts=n,
                   details={"harvest_action": "create_pr"}),
               row("pr_handoff", stage="implement", number=27, ts=n,
                   details={"issue_number": 27, "pr_number": 99, "created": n == 1}))
    append(repo, "tick-003.jsonl", row("launch", stage="implement", number=27, ts=3, dispatch_id="d2"))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert [event["event"] for event in events] == ["result", "pr_handoff", "launch"]


def test_events_separate_first_review_permission_from_observed_children(consumer):
    repo, _ = consumer
    choice = {"effort": "ultra", "effort_source": "first_review", "review_reason": "first_ai_review",
              "delegation_allowed": True, "workspace": "disposable"}
    append(repo, "tick-001.jsonl",
           row("model_resolved", number=7, stage="review", details=choice),
           row("launch", number=7, stage="review", details=choice),
           row("reviewer_skill_observation", number=7, stage="review",
               details={"usage": {"status": "partial"}, "observed_subagents": 1,
                        "subagent_usage": "unknown", "prompt": "private"}),
           row("reviewer_skill_observation", number=8, stage="review",
               details={"usage": {"status": "unavailable"}, "observed_subagents": False,
                        "subagent_usage": "private"}))
    result = run_events(consumer, "--json")
    assert result.returncode == 0 and "private" not in result.stdout
    launch, observation, invalid = [json.loads(line) for line in result.stdout.splitlines()]
    assert launch["event"] == "launch" and launch["details"] == dict(choice, model=None)
    assert observation["event"] == "result" and observation["details"]["observed_subagents"] == 1
    assert invalid["details"]["observed_subagents"] is None
    text = run_events(consumer).stdout
    for part in ("delegation allowed", "first_ai_review", "subagents observed 1",
                 "usage partial", "subagent usage unknown", "subagents observed unknown"):
        assert part in text


def test_events_exposes_only_known_launch_setting_sources(consumer):
    repo, _ = consumer
    append(repo, "tick-001.jsonl", row("launch", number=7, stage="implement", engine="claude",
           details={"model_source": "provider_default", "effort_source": "repository",
                    "effort": "high", "limitation": "private text", "prompt": "private prompt"}),
           row("launch", number=8, stage="review", engine="codex",
               details={"model": "gpt-pinned", "model_source": "cli",
                        "effort": "medium", "effort_source": "codex_config"}),
           row("launch", number=9, stage="fix", engine="claude",
               details={"model_source": "implementer", "effort_source": "private key"}))
    result = run_events(consumer, "--json")
    assert result.returncode == 0 and "private" not in result.stdout + result.stderr
    impl, review, fix = [json.loads(line)["details"] for line in result.stdout.splitlines()]
    assert impl["model"] is None and impl["model_source"] == "provider_default"
    assert impl["effort_source"] == "repository"
    assert (review["model_source"], review["effort_source"]) == ("cli", "codex_config")
    assert fix["model_source"] == "implementer"
    terminal = run_events(consumer).stdout
    assert "model provider default" in terminal and "effort high (repository)" in terminal
    assert "model gpt-pinned (cli)" in terminal and "effort medium (codex_config)" in terminal
    assert "private" not in terminal


def test_events_resolves_reviewer_launch_model_from_matching_metadata(consumer):
    repo, _ = consumer
    append(repo, "tick-001.jsonl", row("model_resolved", number=99, stage="review", engine="codex",
           details={"model": "review-model", "effort": "high"}),
           row("launch", number=99, stage="review", engine="codex", details={"head_sha": "abc", "base_ref": "main"}),
           row("model_resolved", number=100, stage="review", engine="codex", dispatch_id="failed-launch",
               details={"model": "other-model", "effort": "low"}))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(events) == 1
    assert events[0]["details"] == {"model": "review-model", "effort": "high"}


@pytest.mark.parametrize("padding", ["", "longer-replacement" * 50])
def test_events_follow_detects_same_inode_rewrite_at_same_or_larger_size(consumer, padding):
    repo, _ = consumer
    path = append(repo, "tick-001.jsonl", row("launch", number=27, stage="implement"))
    with following(consumer) as lines:
        assert json.loads(lines.get(timeout=10))["number"] == 27
        entry = row("launch", number=28, stage="implement", dispatch_id="d2")
        entry["reason"] = padding
        path.write_text(json.dumps(entry) + "\n")
        assert json.loads(lines.get(timeout=10))["number"] == 28


def test_events_follow_does_not_replay_a_renamed_log(consumer):
    repo, _ = consumer
    path = append(repo, "tick-001.jsonl", row("notify_terminal_label", number=27, stage="review",
                  details={"entity": "pr", "label": "ai:ready-for-human"}),
                  row("notify_terminal_label", number=28, stage="review",
                  details={"entity": "pr", "label": "ai:needs-human-decision"}))
    with following(consumer) as lines:
        assert json.loads(lines.get(timeout=10))["number"] == 27
        assert json.loads(lines.get(timeout=10))["number"] == 28
        path.rename(path.with_name("tick-001-rotated.jsonl"))
        with pytest.raises(queue.Empty):
            lines.get(timeout=1.2)


def test_events_retains_valid_token_counts_and_rejects_unidentified_confirmations(consumer):
    repo, _ = consumer
    append(repo, "tick-001.jsonl", row("reviewer_skill_observation", number=27, stage="review",
           details={"usage": {"status": "complete", "input_tokens": 100, "cached_input_tokens": 80,
                              "output_tokens": 20}}),
           {"ts": 2, "action": "review_handoff"},
           row("revision_handoff", number=27, stage="fix", details={}),
           row("pr_handoff", number=27, stage="review", details={"issue_number": 27, "pr_number": 99, "created": True}))
    result = run_events(consumer, "--json")
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(events) == 1
    assert events[0]["details"]["input_tokens"] == 100
    assert events[0]["details"]["cached_input_tokens"] == 80
    assert events[0]["details"]["output_tokens"] == 20
    assert "malformed" in result.stderr.lower()


def test_events_follow_rotation_with_new_file_keeps_old_cursor(consumer):
    repo, _ = consumer
    path = append(repo, "tick-001.jsonl", row("notify_terminal_label", number=27, stage="review",
                  details={"entity": "pr", "label": "ai:ready-for-human"}))
    with following(consumer) as lines:
        assert json.loads(lines.get(timeout=10))["number"] == 27
        replacement = row("notify_terminal_label", number=29, stage="review",
                          details={"entity": "pr", "label": "ai:ready-for-human"})
        path.write_text(json.dumps(replacement) + "\n")
        assert json.loads(lines.get(timeout=10))["number"] == 29
        path.rename(path.with_name("tick-002-rotated.jsonl"))
        append(repo, path.name, row("launch", number=28, stage="implement", dispatch_id="d2"))
        assert json.loads(lines.get(timeout=10))["number"] == 28
        with pytest.raises(queue.Empty):
            lines.get(timeout=1.2)


# --- Helpers ---


def follow_polls(log, steps, cursor, monkeypatch, capsys):
    """Drive the JSON command with deterministic mutations between real scans."""
    actions = iter(steps)

    def next_poll(_):
        step = next(actions, None)
        if step is None:
            raise KeyboardInterrupt
        step()

    args = ["events", "--repo", "example/consumer", "--log-dir", str(log.parent),
            "--json", "--follow"]
    if cursor:
        args.extend(["--milestones", "--cursor", str(cursor)])
    with monkeypatch.context() as polling:
        polling.setattr(sys, "argv", args)
        polling.setattr(events.time, "sleep", next_poll)
        assert events.main() == 0
    output = capsys.readouterr()
    return list(map(json.loads, output.out.splitlines())), list(map(json.loads, output.err.splitlines()))


def row(action, *, stage="", number=None, ts=1, engine="", dispatch_id="d1", details=None):
    return {"ts": ts, "pr": number, "phase": "dispatch", "stage": stage,
            "action": action, "reason": "", "engine": engine,
            "dispatch_id": dispatch_id, "details": details or {}}


def assert_summary_recovery(consumer, details, valid):
    repo, _ = consumer
    first = append(repo, "tick-a.jsonl", row("tick_crash", ts=100))
    append(repo, "tick-b.jsonl", row("tick_complete", ts=130, details=details))
    append(repo, "tick-c.jsonl", row("tick_complete", ts=140,
           details={"tick_state": {"status": "PARTIAL"}}))

    result = run_events(consumer, "--json")
    assert result.returncode == 0 and json.loads(result.stdout)["event"] == "crash"
    health = json.loads(result.stderr)
    scope = json.loads(subprocess.check_output([
        sys.executable, str(ROOT / "skills/tick/lib/pipeline.py"), "dispatch-scope",
        "--log-dir", str(first.parent), "--json",
    ], cwd=repo))
    assert scope["tick_state"]["status"] == "PARTIAL"
    assert scope["last_completed_tick_at"] == 140
    assert scope["last_successful_tick_completion_at"] == (130 if valid else None)
    assert scope["coverage"]["complete"] is health["history_complete"] is valid
    assert scope["source_health"]["status"] == health["status"] == ("ok" if valid else "degraded")


def append(repo, name, *entries):
    folder = repo / ".claude/worktrees/.tick-log"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    with path.open("a") as stream:
        for entry in entries:
            stream.write(json.dumps(entry) + "\n")
    return path


def snapshot(repo):
    return {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob("*") if p.is_file()}


def run_events(consumer, *args):
    repo, env = consumer
    return subprocess.run(["bash", str(LAUNCHER), "events", *args], cwd=repo,
                          env=env, text=True, capture_output=True, timeout=15)


@contextlib.contextmanager
def following(consumer, *args, health=None):
    repo, env = consumer
    proc = subprocess.Popen(["bash", str(LAUNCHER), "events", "--follow", "--json", *args],
                            cwd=repo, env=env, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    lines = queue.Queue()
    def collect(stream, output):
        for line in stream:
            if output is not None:
                output.put(line)
    workers = [threading.Thread(target=collect, args=pair, daemon=True)
               for pair in ((proc.stdout, lines), (proc.stderr, health))]
    for worker in workers:
        worker.start()
    try:
        yield lines
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        for worker in workers:
            worker.join(timeout=2)
        proc.stdout.close()
        proc.stderr.close()


def mark(consumer):
    result = run_events(consumer, "--mark")
    assert result.returncode == 0, result.stderr
    path = result.stdout.strip()
    assert Path(path).is_absolute(), result.stdout
    return path


def held_escalation(number, *, ts):
    decision = row("escalate", stage="review", number=number, ts=ts, dispatch_id="")
    decision["reason"] = "dispatch setup failed"
    held = row("escalation_comment_retry", stage="review", number=number, ts=ts, dispatch_id="")
    held["reason"] = "holding the pre-dispatch label until the escalation is published"
    return decision, held


def wait_for(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.05)
