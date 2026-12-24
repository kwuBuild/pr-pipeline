"""Read the controller's real summaries without inferring process liveness."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

import pipeline
import tick


@pytest.mark.parametrize("mode,requested,expanded", [
    ("only", {"only": ["#5", "pr:7"]}, ["#5", "pr:9", "pr:7"]),
    ("target", {"target": "#5"}, ["#5", "pr:9"]),
])
def test_scope_cli_projects_controller_summary_and_expanded_items(
    tmp_path, monkeypatch, mode, requested, expanded,
):
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    log = tick.TickLog.open(str(tmp_path))
    append(tmp_path, Path(log.path).name,
           record(now - 20, "tick_scope_requested", mode=mode, **requested),
           record(now - 15, f"{mode}_scope_resolved", scope=expanded, **requested))
    for action in ("launch", "launch", "skip", "harvest", "escalate", "kill_escalate", "revert"):
        log.log(pr=5, phase="dispatch", stage="review", action=action, reason="")
    state = pipeline.derive_tick_state(
        status="PARTIAL", in_flight_count=3, has_actionable_queue=True, held_count=4,
    )
    tick._log_tick_summary(log, True, state, pipeline.CadenceDecision(270, False, "busy"))
    cmd = [sys.executable, pipeline.__file__, "dispatch-scope", "--log-dir", "."]
    result = subprocess.run([*cmd, "--json"], text=True, capture_output=True, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    snapshot = json.loads(result.stdout)
    assert snapshot["schema_version"] == 1
    assert snapshot["source_health"]["status"] == "ok"
    assert snapshot["source_log"] == snapshot["completion_source_log"] == Path(log.path).name
    assert snapshot["scope"] == {
        "mode": mode, "targets": requested.get("only", ["#5"]), "items": expanded,
        "resolution": "resolved",
    }
    assert snapshot["observed_at"] >= now
    assert snapshot["tick_started_at"] == now - 20
    assert snapshot["tick_completed_at"] == snapshot["last_completed_tick_at"] == now
    assert snapshot["evidence_state"] == "active"
    assert snapshot["next_wake_at"] == now + 270
    assert snapshot["tick_state"] == {
        "status": "PARTIAL", "in_flight": "3", "queue": "true", "quiescent": "false", "held": "4",
    }
    assert snapshot["action_counts"] == {
        "launched": 2, "harvested": 1, "skipped": 1, "escalated": 2, "reverted": 1,
    }
    assert snapshot["cadence"] == {"next_wake_seconds": 270, "stop": False, "reason": "busy"}
    assert "log evidence active:" in subprocess.check_output(cmd, cwd=tmp_path, text=True)


@pytest.mark.parametrize("middle,success", [("ok", 111), ("PARTIAL", None), ("FAILED", None)])
def test_retained_recovery_and_newer_incomplete_tick_are_separate(tmp_path, middle, success):
    append(tmp_path, "tick-001.jsonl", record(100, "tick_crash"))
    append(tmp_path, "tick-002.jsonl", record(110, "tick_scope_requested", mode="full"),
           record(111, "tick_complete", tick_state={"status": middle}))
    append(tmp_path, "tick-003.jsonl", record(120, "tick_scope_requested", mode="full"),
           record(121, "tick_complete", tick_state={"status": "PARTIAL"}, launched=0,
                  cadence={"next_wake_seconds": 90, "stop": False, "reason": "retry"}))
    append(tmp_path, "tick-004.jsonl", record(130, "tick_scope_requested", mode="target", target="#3"))
    append(tmp_path, "tick-005.jsonl", record(131, "lock_held"))
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=140)
    assert result["scope"] == {"mode": "target", "targets": ["#3"], "items": None,
                               "resolution": "requested"}
    assert result["evidence_state"] == "active"
    assert result["source_log"] == "tick-004.jsonl"
    assert result["tick_started_at"] == 130
    assert result["tick_completed_at"] is result["next_wake_at"] is None
    assert result["last_completed_tick_at"] == 121
    assert result["completion_source_log"] == "tick-003.jsonl"
    assert result["tick_state"]["status"] == "PARTIAL"
    assert result["cadence"]["reason"] == "retry"
    assert result["action_counts"]["launched"] == 0
    assert result["last_successful_tick_completion_at"] == success
    assert result["success_source_log"] == ("tick-002.jsonl" if success else None)
    assert result["coverage"] == {"retained_logs": 5, "oldest_retained_at": 100,
                                  "newest_retained_at": 131, "complete": True}
    assert pipeline.dispatch_scope_snapshot(str(tmp_path), now=1931)["evidence_state"] == "STALE"


def test_earlier_tick_finishes_after_concurrent_prelock_failure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tick, "repo_root", lambda: str(tmp_path))
    now = 100
    monkeypatch.setattr(time, "time", lambda: now)
    lock = tick.TickLock(tick.TICK_LOCK_PATH)
    assert lock.acquire()
    try:
        running = tick.TickLog.open(tick.TICK_LOG_DIR)
        tick._log_requested_scope(running, ("pr", 7), None)
        running.log(pr=7, phase="dispatch", stage="review", action="launch", reason="")
        now = 105
        assert tick.main(**tick.parse_cli_args(["pr:bad"])) == 1
        failed = Path(pipeline.latest_tick_log_path(tick.TICK_LOG_DIR))
        assert failed.name != Path(running.path).name
        now = 130
        tick._log_tick_summary(running, True, pipeline.derive_tick_state(status="ok"),
                               pipeline.CadenceDecision(90, False, "busy"))
    finally:
        lock.release()
    result = pipeline.dispatch_scope_snapshot(tick.TICK_LOG_DIR, now=140)
    assert (result["source_log"], result["tick_completed_at"]) == (failed.name, 105)
    assert result["last_completed_tick_at"] == result["last_successful_tick_completion_at"] == 130
    assert result["completion_source_log"] == result["success_source_log"] == Path(running.path).name
    assert result["tick_state"]["status"] == "ok"
    assert result["action_counts"]["launched"] == 1
    assert result["cadence"] == {"next_wake_seconds": 90, "stop": False, "reason": "busy"}
    assert result["coverage"]["complete"]
    assert tick.TickLog.tail_dir(tick.TICK_LOG_DIR)[-1]["details"]["tick_state"]["status"] == "FAILED"


def test_pruned_log_handle_cannot_read_another_ticks_actions(tmp_path, monkeypatch):
    now = 100
    monkeypatch.setattr(time, "time", lambda: now)
    first = tick.TickLog.open(str(tmp_path))
    now = 105
    second = tick.TickLog.open(str(tmp_path), keep=0)
    assert not Path(first.path).exists()
    second.log(pr=8, phase="dispatch", stage="review", action="launch", reason="")
    assert first.tail() == []
    assert second.tail() == tick.TickLog.tail_dir(str(tmp_path))


def test_completion_and_success_use_time_then_file_and_record_order(tmp_path):
    append(tmp_path, "tick-a.jsonl", record(150, "tick_complete", tick_state={"status": "ok"}),
           record(160, "tick_complete", tick_state={"status": "PARTIAL"}, launched=1))
    append(tmp_path, "tick-b.jsonl", record(150, "tick_complete", tick_state={"status": "ok"}),
           record(160, "tick_complete", tick_state={"status": "PARTIAL"}, launched=2),
           record(160, "tick_complete", tick_state={"status": "FAILED"}, launched=3),
           record(120, "tick_complete", tick_state={"status": "ok"}, launched=4))
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=170)
    assert result["success_source_log"] == result["completion_source_log"] == "tick-b.jsonl"
    assert result["last_successful_tick_completion_at"] == 150
    assert result["last_completed_tick_at"] == result["tick_completed_at"] == 160
    assert result["action_counts"]["launched"] == 3
    assert result["tick_state"]["status"] == "FAILED"


def test_legacy_summary_does_not_infer_success_start_or_counts(tmp_path):
    append(tmp_path, "tick-001.jsonl", record(123, "tick_complete", reconcile_ok=True))
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=130)
    assert result["scope"] is result["tick_started_at"] is None
    assert result["tick_completed_at"] == 123
    assert result["last_successful_tick_completion_at"] is None
    assert result["coverage"]["complete"] is False
    assert result["evidence_state"] == "STALE"
    for key in ("tick_state", "action_counts", "cadence"):
        assert result[key] and all(value is None for value in result[key].values())


def test_schedule_stop_and_failed_outcome_are_independent(tmp_path):
    append(tmp_path, "tick-001.jsonl",
           record(100, "only_scope_unreadable", only=["#7"]),
           record(110, "tick_complete", tick_state={"status": "FAILED"},
                  cadence={"next_wake_seconds": 0, "stop": True, "reason": "settled"}))
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=999)
    assert result["scope"]["resolution"] == "unreadable"
    assert result["scope"]["items"] is None
    assert result["tick_state"]["status"] == "FAILED"
    assert result["evidence_state"] == "ended" and result["next_wake_at"] is None
    assert result["cadence"]["reason"] == "settled"
    assert result["last_successful_tick_completion_at"] is None

    append(tmp_path, "tick-002.jsonl", record(120, "tick_scope_requested", mode="full"),
           record(122, "tick_complete", tick_state={"status": "ok"},
                  cadence={"next_wake_seconds": 60, "stop": False, "reason": "busy"}))
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=303)
    assert result["evidence_state"] == "STALE"
    assert result["next_wake_at"] == 182
    append(tmp_path, "tick-003.jsonl", {"ts": 123, "action": "loop_only_stop", "reason": "done"})
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=303)
    assert result["scope"]["mode"] == "full"
    assert result["source_log"] == "tick-002.jsonl"
    assert result["evidence_state"] == "ended" and result["next_wake_at"] is None
    assert result["loop_stop"] == {"source_log": "tick-003.jsonl", "at": 123, "reason": "done"}
    assert result["tick_state"]["status"] == "ok"
    assert result["cadence"]["stop"] is False
    assert result["last_successful_tick_completion_at"] == 122


@pytest.mark.parametrize("field,invalid,state,banner", [
    ("next_wake_seconds", None, "ended", "STALE"),
    ("next_wake_seconds", -1, "ended", "ended"),
    ("stop", None, "STALE", "active"),
    ("stop", "false", "STALE", "active"),
    ("reason", None, "ended", "ended"),
])
def test_partial_stopping_cadence_never_advertises_a_wake(tmp_path, field, invalid, state, banner):
    decision = pipeline.compute_next_wake(in_flight_count=0, is_quiescent=True,
                                          heartbeat_seconds=900, quiescent_stop_after=1)
    assert decision.stop and decision.next_wake_seconds == 900
    cadence = {"stop": decision.stop, "next_wake_seconds": decision.next_wake_seconds,
               "reason": decision.reason}
    if invalid is None:
        del cadence[field]
    else:
        cadence[field] = invalid
    append(tmp_path, "tick-a.jsonl", record(110, "tick_complete", tick_state={"status": "ok"},
                                           cadence=cadence))
    snapshot = pipeline.dispatch_scope_snapshot(str(tmp_path), now=120)
    assert snapshot["cadence"][field] is None
    assert snapshot["evidence_state"] == state and snapshot["next_wake_at"] is None
    assert snapshot["source_health"]["status"] == ("ok" if invalid is None else "degraded")
    assert f"log evidence {banner}:" in pipeline.dispatch_scope_report(str(tmp_path), now=120)


@pytest.mark.parametrize("interval,wake", [(1, 253402300799.5), (2, None), (10**13, None)])
def test_snapshot_bounds_only_the_absolute_wake_time(tmp_path, interval, wake):
    completed = 253402300798.5
    append(tmp_path, "tick-a.jsonl", record(completed, "tick_complete", tick_state={"status": "ok"},
                                           cadence={"stop": False, "next_wake_seconds": interval}))
    snapshot = pipeline.dispatch_scope_snapshot(str(tmp_path), now=completed)
    assert snapshot["next_wake_at"] == wake
    assert snapshot["cadence"]["next_wake_seconds"] == interval
    assert snapshot["last_successful_tick_completion_at"] == completed


def test_scope_storage_health_distinguishes_absence_empty_and_scan_failure(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    result = pipeline.dispatch_scope_snapshot(str(logs), now=42)
    assert not logs.exists()
    assert result["source_health"]["status"] == "absent"
    assert result["evidence_state"] is result["last_successful_tick_completion_at"] is None
    assert not result["coverage"]["complete"]
    logs.mkdir()
    (logs / "notes").touch()
    assert pipeline.dispatch_scope_snapshot(str(logs), now=42)["source_health"]["status"] == "empty"

    def deny(path):
        raise PermissionError

    monkeypatch.setattr(os, "listdir", deny)
    result = pipeline.dispatch_scope_snapshot(str(logs), now=42)
    assert result["source_health"]["status"] == "unreadable"
    assert result["source_health"]["error"] == "PermissionError"
    assert result["coverage"]["retained_logs"] is None


def test_bad_logs_preserve_usable_evidence_and_do_not_invent_recovery(tmp_path):
    append(tmp_path, "tick-001.jsonl", record(10, "tick_crash"))
    (tmp_path / "tick-002.jsonl").mkdir()
    path = tmp_path / "tick-003.jsonl"
    path.write_bytes(b'{bad\n\xff\n[]\n{}\n{"action":[],"ts":11}\n{"action":"x","ts":NaN}\n')
    append(tmp_path, path.name, record(12, "tick_complete", tick_state={"status": "PARTIAL"}))
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=15)
    health = result["source_health"]
    assert health["status"] == "degraded"
    assert health["unreadable_logs"] == {"tick-002.jsonl": "IsADirectoryError"}
    assert health["malformed_records"] == {path.name: 6}
    assert not result["coverage"]["complete"]
    assert result["source_log"] == path.name
    assert result["tick_state"]["status"] == "PARTIAL"
    assert result["last_successful_tick_completion_at"] is None


def test_partial_last_line_requires_newline_even_when_parseable(tmp_path):
    path = tmp_path / "tick-001.jsonl"
    path.write_text(json.dumps(record(2, "tick_complete", tick_state={"status": "ok"})))
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=3)
    assert result["source_health"]["status"] == "pending"
    assert result["source_health"]["pending_logs"] == [path.name]
    assert result["source_health"]["malformed_records"] == {}
    assert result["evidence_state"] is result["last_successful_tick_completion_at"] is None
    assert not result["coverage"]["complete"]
    with path.open("ab") as stream:
        stream.write(b"\n{")
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=4)
    assert result["last_successful_tick_completion_at"] == 2
    assert result["source_health"]["status"] == "pending"
    with path.open("ab") as stream:
        stream.write(b"\n")
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=5)
    assert result["source_health"]["status"] == "degraded"
    assert result["source_health"]["malformed_records"] == {path.name: 1}
    assert result["last_successful_tick_completion_at"] == 2


def test_malformed_observations_are_never_usable_as_counts_or_success(tmp_path):
    name = "tick-001.jsonl"
    append(tmp_path, name,
           record(11, "only_scope_resolved", only=["#4"], scope=[{}]),
           record(12, "tick_complete", tick_state={"status": ["ok"], "in_flight": False},
                  cadence={"stop": "false", "next_wake_seconds": True, "reason": []},
                  harvested=True, launched=-1, skipped=float("inf"), escalated=2))
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=13)
    assert result["source_health"]["malformed_records"] == {name: 2}
    assert result["source_health"]["status"] == "degraded"
    assert result["scope"]["resolution"] == "malformed"
    assert result["scope"]["items"] is None
    assert result["tick_state"]["status"] is result["tick_state"]["in_flight"] is None
    assert result["next_wake_at"] is result["last_successful_tick_completion_at"] is None
    assert result["action_counts"] == {
        "launched": None, "harvested": None, "skipped": None, "escalated": 2, "reverted": None,
    }
    assert all(v is None for v in result["cadence"].values())
    json.dumps(result, allow_nan=False)


def test_new_empty_log_is_not_proof_of_full_retained_coverage(tmp_path):
    append(tmp_path, "tick-001.jsonl", record(20, "tick_complete", tick_state={"status": "ok"}))
    (tmp_path / "tick-002.jsonl").touch()
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=21)
    assert result["source_health"]["status"] == "pending"
    assert result["source_health"]["pending_logs"] == ["tick-002.jsonl"]
    assert result["last_successful_tick_completion_at"] == 20
    assert not result["coverage"]["complete"]


def test_resolved_scope_without_request_keeps_banner_timing_but_no_start(tmp_path):
    append(tmp_path, "tick-001.jsonl",
           record(300, "target_scope_resolved", target="pr:1", scope=["pr:1"]))
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=301)
    assert "log evidence active" in pipeline.dispatch_scope_report(str(tmp_path), now=301)
    assert result["evidence_state"] == "active"
    assert result["tick_started_at"] is result["tick_completed_at"] is None


def test_malformed_only_expansion_preserves_requested_items_in_banner_and_json(tmp_path):
    append(tmp_path, "tick-001.jsonl",
           record(100, "only_scope_resolved", only=["#7", "pr:12"], scope=[]))
    banner = pipeline.dispatch_scope_report(str(tmp_path), now=110)
    assert banner.startswith("--only #7,pr:12 (scope record malformed) · log evidence active:")
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=110)
    assert result["source_health"]["status"] == "degraded"
    assert result["scope"] == {"mode": "only", "targets": ["#7", "pr:12"],
                               "items": None, "resolution": "malformed"}


@pytest.mark.parametrize("mode,selection", [("target", {"target": "pr:7"}), ("only", {"only": ["pr:7"]})])
def test_damaged_resolution_keeps_the_explicit_request(tmp_path, mode, selection):
    name = "tick-a.jsonl"
    append(tmp_path, name, record(100, "tick_scope_requested", mode=mode, **selection),
           record(110, f"{mode}_scope_resolved", scope=["pr:7"]))
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=120)
    assert result["scope"] == {"mode": mode, "targets": ["pr:7"], "items": ["pr:7"],
                               "resolution": "malformed"}
    assert result["source_health"]["malformed_records"] == {name: 1}
    assert not result["coverage"]["complete"]


@pytest.mark.parametrize("mode,selection,action,resolved", [
    ("target", {"target": "pr:7"}, "target_scope_resolved", {"target": "pr:7", "scope": ["pr:8"]}),
    ("target", {"target": "pr:7"}, "target_scope_resolved", {"target": "pr:8", "scope": ["pr:8"]}),
    ("only", {"only": ["pr:7"]}, "only_scope_resolved", {"only": ["pr:7"], "scope": ["pr:8"]}),
    ("only", {"only": ["pr:7"]}, "only_scope_unreadable", {"only": ["#8"]}),
    ("only", {"only": ["pr:7"]}, "target_scope_resolved", {"target": "pr:7", "scope": ["pr:7"]}),
])
def test_contradictory_scope_never_overrides_the_requested_selection(
    tmp_path, mode, selection, action, resolved,
):
    name = "tick-a.jsonl"
    append(tmp_path, name, record(100, "tick_scope_requested", mode=mode, **selection),
           record(110, action, **resolved))
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=120)
    assert result["scope"] == {"mode": mode, "targets": ["pr:7"], "items": None,
                               "resolution": "malformed"}
    assert result["source_health"]["malformed_records"] == {name: 1}
    assert not result["coverage"]["complete"]


@pytest.mark.parametrize("targets,items,valid", [
    (["pr:7"], ["pr:7", "pr:8"], False),
    (["#5"], ["#5", "#6"], False),
    (["#5"], ["#5", "pr:6", "pr:7"], False),
    (["#5", "#6"], ["#6", "#5"], False),
    (["#5", "pr:7"], ["#5", "pr:7", "pr:7"], False),
    (["#5", "pr:7", "pr:9"], ["#5", "pr:9", "pr:7"], True),
])
def test_expansion_obeys_controller_order_and_first_occurrence(tmp_path, targets, items, valid):
    append(tmp_path, "tick-a.jsonl", record(100, "tick_scope_requested", mode="full"))
    append(tmp_path, "tick-b.jsonl", record(110, "only_scope_resolved", only=targets, scope=items))
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=120)
    assert result["scope"]["targets"] == targets  # No request carried across logs.
    assert result["scope"]["items"] == (items if valid else None)
    assert result["scope"]["resolution"] == ("resolved" if valid else "malformed")
    assert result["source_health"]["status"] == ("ok" if valid else "degraded")


def test_empty_resolved_target_keeps_legacy_banner_but_degrades_json(tmp_path):
    append(tmp_path, "tick-001.jsonl",
           record(100, "target_scope_resolved", target="", scope=["#7"]))
    banner = pipeline.dispatch_scope_report(str(tmp_path), now=110)
    assert banner.startswith("target  (scope #7) · log evidence active:")
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=110)
    assert result["source_health"]["status"] == "degraded"
    assert result["scope"]["resolution"] == "malformed"
    assert result["scope"]["targets"] is None


def test_json_invalid_scope_tokens_do_not_become_dispatch_items(tmp_path):
    append(tmp_path, "tick-001.jsonl",
           record(100, "only_scope_resolved", only=["#7"], scope=["#7", "bad"]))
    result = pipeline.dispatch_scope_snapshot(str(tmp_path), now=100)
    assert result["source_health"]["status"] == "degraded"
    assert result["scope"]["items"] is None and result["scope"]["targets"] == ["#7"]


def test_startup_context_dates_the_tick_before_request_without_exposing_environment(tmp_path, monkeypatch):
    now = 100
    monkeypatch.setattr(time, "time", lambda: now)
    log = tick.TickLog.open(str(tmp_path))
    tick._log_startup_context(log)
    first = pipeline.dispatch_scope_snapshot(str(tmp_path), now=101)
    assert first["tick_started_at"] == 100 and first["evidence_state"] == "active"
    assert first["scope"] is first["tick_completed_at"] is None
    now = 102
    tick._log_requested_scope(log, None, None)
    now = 110
    tick._log_tick_summary(log, True, pipeline.derive_tick_state(status="ok"))
    finished = pipeline.dispatch_scope_snapshot(str(tmp_path), now=111)
    assert finished["tick_started_at"] == 100 and finished["tick_completed_at"] == 110
    assert finished["scope"]["mode"] == "full"
    assert all(f'"{key}"' not in json.dumps(finished) for key in ("pid", "path", "cwd"))


# --- Helpers ---


def record(ts, action, **details):
    return {"ts": ts, "action": action, "details": details}


def append(directory, name, *entries):
    for entry in entries:
        pipeline.append_tick_entry(str(directory / name), entry)
