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
