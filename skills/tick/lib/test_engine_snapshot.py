"""Versioned engine observations use the same evidence as harvest and status."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from unittest import mock

import pytest
import tick


@pytest.fixture
def marker():
    return {
        "stage": "review", "engine": "codex", "pr_number": 7,
        "base_ref": "main", "base_sha": "b1", "head_sha": "h1",
        "pre_label": "ai:implemented", "dispatch_id": "review-7",
        "deadline": 2000, "stall_seconds": 60, "stall_startup_grace_seconds": 120,
        "pid": 123, "pgid": 123, "start_time": 1000,
    }


def test_engine_snapshot_cli_exposes_lease_and_separate_loop_truth(tmp_path, marker):
    for key in ("pid", "pgid", "start_time"):
        del marker[key]
    marker["state"] = "launching"
    worktree = tmp_path / "pr-7"
    worktree.mkdir()
    path = worktree / "dispatch.json"
    path.write_text(json.dumps(marker))
    cmd = [sys.executable, tick.__file__, "engine-progress", "--wt-root", "."]
    result = subprocess.run([*cmd, "--json"], cwd=tmp_path, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    snapshot = json.loads(result.stdout)
    assert snapshot["schema_version"] == 1
    assert snapshot["source_health"]["status"] == "ok"
    assert snapshot["loop_process"]["record_present"] is False
    assert snapshot["loop_process"]["state"] == "unavailable"
    row, = snapshot["engines"]
    assert row["name"] == "pr-7"
    assert row["observed_at"] == snapshot["observed_at"] > 0
    assert row["marker_mtime"] == path.stat().st_mtime
    assert (row["classification"], row["identity"]) == ("launching", "unknown")
    for key in ("stage", "engine", "deadline", "dispatch_id", "stall_seconds",
                "stall_startup_grace_seconds"):
        assert row[key] == marker[key]
    for key in ("pid", "start_time", "progress_at", "progress_age_seconds",
                "effective_threshold_seconds"):
        assert row[key] is None
    assert (row["label"], row["progress_source"]) == ("-", "none")
    assert subprocess.check_output(cmd, cwd=tmp_path, text=True) == "pr-7\t-\n"


@pytest.mark.parametrize("stage,live_start,pid_alive,group_alive,artifact,expected,identity", [
    ("review", 1000, True, True, "heartbeat", "live", "matched"),
    ("review", None, True, False, None, "live", "unknown"),
    ("implement", None, False, True, "result", "live", "unknown"),
    ("fix", 1500, True, True, None, "stale", "mismatched"),
    ("review", 1000, True, True, "overdue", "hung", "matched"),
    ("fix", None, False, False, "result", "complete", "dead"),
    ("review", 1000, True, True, "review", "complete", "matched"),
    ("review", None, False, False, "failure", "failed", "dead"),
])
def test_snapshot_matches_harvest_and_text(tmp_path, marker, monkeypatch, stage, live_start,
                                           pid_alive, group_alive, artifact, expected, identity):
    monkeypatch.setattr(tick.time, "time", lambda: 1300)
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: live_start)
    monkeypatch.setattr(tick.process_control, "pid_is_alive", lambda pid: pid_alive)
    monkeypatch.setattr(tick.process_control, "pgid_is_alive", lambda pid: group_alive)
    marker.update(stage=stage, pre_label={"implement": "ai:available", "fix": "ai:changes-requested",
                                          "review": "ai:implemented"}[stage])
    worktree = tmp_path / ("issue-7" if stage == "implement" else "pr-7")
    worktree.mkdir()
    if artifact == "overdue":
        marker["deadline"] = 1299
    if artifact == "heartbeat":
        beat = worktree / "heartbeat"
        beat.touch()
        os.utime(beat, (1200, 1200))
    if artifact == "result":
        (worktree / "result.json").write_text("{}")
    if artifact in ("review", "failure"):
        envelope = {"dispatch_id": marker["dispatch_id"], "wrapper_pid": 123, "start_time": 1000,
                    "exit_status": 0, "result_valid": True}
        if artifact == "failure":
            envelope.update(exit_status=1, result_valid=False, error_class="EngineExitError")
        else:
            (worktree / "review.json").write_text("{}")
        (worktree / "completion.json").write_text(json.dumps(envelope))
    (worktree / "dispatch.json").write_text(json.dumps(marker))
    row, = tick.engine_progress_snapshot(str(tmp_path))["engines"]
    harvest = tick._classify_marker(str(worktree), marker, result_file=tick._stage_result_file(stage))
    assert (row["classification"], row["identity"]) == harvest[:2] == (expected, identity)
    assert [(row["name"], row["label"])] == tick.engine_progress_report(str(tmp_path))
    if artifact == "heartbeat":
        assert (row["progress_source"], row["progress_at"], row["progress_age_seconds"],
                row["effective_threshold_seconds"], row["label"]) == ("heartbeat", 1200, 100, 60, "STALLED-1m")
    else:
        assert (row["progress_source"], row["progress_at"], row["progress_age_seconds"],
                row["effective_threshold_seconds"]) == ("start_time", 1000, 300, 180)


def test_heartbeat_during_identity_probe_has_no_negative_silence(tmp_path, marker, monkeypatch):
    worktree = tmp_path / "pr-7"
    worktree.mkdir()
    (worktree / "dispatch.json").write_text(json.dumps(marker))
    monkeypatch.setattr(tick.time, "time", lambda: 1300)

    def probe(pid):
        beat = worktree / "heartbeat"
        beat.touch()
        os.utime(beat, (1300.02, 1300.02))
        return 1000

    monkeypatch.setattr(tick.process_control, "get_process_start_time", probe)
    row, = tick.engine_progress_snapshot(str(tmp_path))["engines"]
    assert row["progress_at"] > row["observed_at"]
    assert row["progress_age_seconds"] == 0 and row["label"] == "quiet-0m"


def test_engine_snapshot_distinguishes_enumeration_outcomes(tmp_path, monkeypatch):
    root = tmp_path / "worktrees"
    assert tick.engine_progress_snapshot(str(root))["source_health"]["status"] == "absent"
    assert not root.exists()
    root.mkdir()
    (root / "issue-7-attempts").touch()
    (root / "pr-7").mkdir()  # A worktree without a dispatch marker.
    assert tick.engine_progress_snapshot(str(root))["source_health"]["status"] == "empty"

    def deny(path):
        raise PermissionError

    monkeypatch.setattr(os, "listdir", deny)
    result = tick.engine_progress_snapshot(str(root))
    assert result["source_health"] == {"status": "unreadable", "error": "PermissionError"}
    assert result["engines"] == []


def test_engine_snapshot_preserves_named_failures_and_good_rows(tmp_path, marker, monkeypatch):
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000)
    del marker["stall_seconds"], marker["stall_startup_grace_seconds"]
    for n, data in enumerate([b"{", b"[]", b"{}", b"\xff", None,
                              json.dumps(dict(marker, pid=True)).encode(),
                              json.dumps(marker).encode()], 1):
        worktree = tmp_path / f"pr-{n}"
        worktree.mkdir()
        path = worktree / "dispatch.json"
        if data is None:
            path.mkdir()
        else:
            path.write_bytes(data)
    result = tick.engine_progress_snapshot(str(tmp_path))
    assert result["source_health"]["status"] == "degraded"
    rows = result["engines"]
    assert [r["name"] for r in rows] == [f"pr-{n}" for n in range(1, 8)]
    assert [r["source_health"]["marker"] for r in rows] == [
        "malformed", "malformed", "malformed", "malformed", "unreadable", "malformed", "ok",
    ]
    assert all(r["classification"] is None and r["label"] == "?" for r in rows[:-1])
    good = rows[-1]
    assert good["effective_threshold_seconds"] == (
        tick.ENGINE_STALL_SECONDS + tick.ENGINE_STALL_STARTUP_GRACE_SECONDS
    )
    assert good["stall_seconds"] is good["stall_startup_grace_seconds"] is None


def test_dangling_marker_and_loop_record_are_identifiable_read_failures(tmp_path):
    worktree = tmp_path / "pr-7"
    worktree.mkdir()
    (worktree / "dispatch.json").symlink_to("missing")
    state = tmp_path / ".tick-state"
    state.mkdir()
    (state / "loop.json").symlink_to("missing")
    snapshot = tick.engine_progress_snapshot(str(tmp_path))
    assert snapshot["source_health"]["status"] == "degraded"
    row, = snapshot["engines"]
    assert (row["name"], row["source_health"]["marker"], row["label"]) == ("pr-7", "unreadable", "?")
    assert row["classification"] is row["marker_mtime"] is None
    assert tick.engine_progress_report(str(tmp_path)) == []
    loop = snapshot["loop_process"]
    assert loop["record_present"] is True and loop["reason"] == "record_unreadable"


@pytest.mark.parametrize("stage", ["review", "fix", "implement"])
def test_dangling_nested_artifacts_do_not_establish_startup_silence(tmp_path, marker, monkeypatch, stage):
    monkeypatch.setattr(tick.time, "time", lambda: 1300)
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000)
    marker.update(stage=stage, pre_label={"review": "ai:implemented", "fix": "ai:changes-requested",
                                          "implement": "ai:available"}[stage])
    path = tmp_path / ("issue-7" if stage == "implement" else "pr-7")
    path.mkdir()
    (path / "dispatch.json").write_text(json.dumps(marker))
    result = tick._stage_result_file(stage)
    for artifact in ("heartbeat", "completion.json", result):
        (path / artifact).symlink_to("missing")
    snapshot = tick.engine_progress_snapshot(str(tmp_path))
    assert snapshot["source_health"]["status"] == "degraded"
    row, = snapshot["engines"]
    assert row["source_health"]["heartbeat"] == row["source_health"]["result"] == "unreadable"
    assert row["source_health"]["completion"] == ("unreadable" if stage == "review" else "not_applicable")
    assert row["label"] == "?" and row["progress_source"] is row["progress_at"] is None
    assert row["classification"] == tick._classify_marker(str(path), marker, result_file=result)[0] == "live"


def test_dangling_worktree_root_is_unreadable(tmp_path):
    root = tmp_path / "worktrees"
    root.symlink_to("missing")
    snapshot = tick.engine_progress_snapshot(str(root))
    assert snapshot["source_health"] == {"status": "unreadable", "error": "FileNotFoundError"}


@pytest.mark.parametrize("source,path,operation", [
    ("marker_mtime", "dispatch.json", "fstat"),
    ("heartbeat", "heartbeat", "stat"),
    ("completion", "completion.json", "stat"),
    ("completion", "completion.json", "open"),
    ("result", "review.json", "stat"),
    ("result", "result.json", "stat"),
])
def test_snapshot_exposes_failed_artifact_reads_without_changing_harvest(
    tmp_path, marker, monkeypatch, source, path, operation,
):
    worktree = tmp_path / "pr-7"
    worktree.mkdir()
    monkeypatch.setattr(tick.time, "time", lambda: 1300)
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000)
    if path == "result.json":
        marker.update(stage="fix", pre_label="ai:changes-requested")
    else:
        write_capture_envelope(worktree, marker)
    result = tick._stage_result_file(marker["stage"])
    (worktree / result).touch()  # Captured empty review still enters validation.
    (worktree / "dispatch.json").write_text(json.dumps(marker))
    original = os.stat if operation == "stat" else open

    def deny(filename, *args, **kwargs):
        if str(filename) == str(worktree / path):
            raise PermissionError(path)
        return original(filename, *args, **kwargs)

    if operation == "fstat":
        probe = mock.Mock(wraps=os)
        probe.fstat.side_effect = PermissionError(path)
        monkeypatch.setattr(tick, "os", probe)
    elif operation == "stat":
        monkeypatch.setattr(os, "stat", deny)
    else:
        monkeypatch.setattr("builtins.open", deny)
    snapshot = tick.engine_progress_snapshot(str(tmp_path))
    row, = snapshot["engines"]
    assert snapshot["source_health"]["status"] == "degraded"
    assert row["source_health"][source] == "unreadable"
    assert row["classification"] == tick._classify_marker(
        str(worktree), marker, result_file=result,
    )[0]
    if source == "heartbeat":
        assert row["label"] == "?"
        for key in ("progress_source", "progress_at", "progress_age_seconds", "effective_threshold_seconds"):
            assert row[key] is None
    else:
        assert row["progress_source"] == "start_time"
    if source == "marker_mtime":
        assert row["marker_mtime"] is None
        assert row["classification"] == "complete"


def test_missing_optional_artifacts_are_distinct_from_corrupt_envelope(tmp_path, marker, monkeypatch):
    worktree = tmp_path / "pr-7"
    worktree.mkdir()
    (worktree / "dispatch.json").write_text(json.dumps(marker))
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000)
    snapshot = tick.engine_progress_snapshot(str(tmp_path))
    assert snapshot["source_health"]["status"] == "ok"
    row, = snapshot["engines"]
    assert row["source_health"] == {
        "marker": "ok", "marker_mtime": "ok", "heartbeat": "absent",
        "result": "absent", "completion": "absent",
    }
    (worktree / "completion.json").write_bytes(b"{")
    snapshot = tick.engine_progress_snapshot(str(tmp_path))
    assert snapshot["source_health"]["status"] == "degraded"
    row, = snapshot["engines"]
    assert row["source_health"]["completion"] == "malformed"
    assert row["classification"] == tick._classify_marker(
        str(worktree), marker, result_file="review.json",
    )[0]
    assert row["label"] == "?"


def test_versioned_reviewer_admission_cannot_use_stray_write_result(tmp_path, marker, monkeypatch):
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000)
    write_capture_envelope(tmp_path, marker)
    (tmp_path / "result.json").write_text("{}")
    assert tick._classify_marker(str(tmp_path), marker)[0] == "stale"
    (tmp_path / "review.json").touch()
    assert tick._classify_marker(str(tmp_path), marker)[0] == "complete"


def test_marker_time_belongs_to_the_record_read_during_atomic_replacement(tmp_path, marker, monkeypatch):
    worktree = tmp_path / "pr-7"
    worktree.mkdir()
    path = worktree / "dispatch.json"
    path.write_text(json.dumps(marker))
    os.utime(path, (1234, 1234))
    replacement = worktree / "replacement"
    replacement.write_text(json.dumps(dict(marker, dispatch_id="next")))
    original = json.load

    def read_then_replace(handle):
        parsed = original(handle)
        if handle.name == str(path):
            replacement.replace(path)
        return parsed

    monkeypatch.setattr(json, "load", read_then_replace)
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000)
    row, = tick.engine_progress_snapshot(str(tmp_path))["engines"]
    assert (row["dispatch_id"], row["marker_mtime"]) == ("review-7", 1234)


def test_duplicate_json_option_does_not_become_the_worktree_path(capsys):
    assert tick._cmd_engine_progress(["--json", "--wt-root", "--json"]) == 2
    assert not capsys.readouterr().out


@pytest.mark.parametrize("payload,error", [
    (b"\xff", UnicodeDecodeError),
    (b"[" * 100_000, RecursionError),
], ids=["invalid-utf8", "too-deep"])
def test_unparseable_envelope_does_not_relax_harvest_or_stop_observation(
    tmp_path, marker, monkeypatch, payload, error,
):
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000)
    path = tmp_path / "pr-7"
    path.mkdir()
    marker["report_protocol_version"] = tick.pipeline.review_reports.VERSION
    (path / "dispatch.json").write_text(json.dumps(marker))
    (path / "completion.json").write_bytes(payload)
    (path / "review.json").touch()
    with pytest.raises(error):
        tick._classify_marker(str(path), marker, result_file="review.json")
    result = tick.engine_progress_snapshot(str(tmp_path))
    row, = result["engines"]
    assert result["source_health"]["status"] == "degraded"
    assert row["source_health"]["completion"] == "malformed"
    assert row["classification"] is None and row["label"] == "?"
    assert row["source_health"]["result"] == "ok"
    assert row["identity"] == "matched" and row["progress_at"] == 1000


def test_unbound_marker_keeps_progress_without_granting_harvest_authority(tmp_path, marker, monkeypatch):
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000)
    monkeypatch.setattr(tick.time, "time", lambda: 1020)
    del marker["dispatch_id"]
    path = tmp_path / "pr-7"
    path.mkdir()
    (path / "dispatch.json").write_text(json.dumps(marker))
    assert not tick.pipeline.valid_marker(marker)
    row, = tick.engine_progress_snapshot(str(tmp_path))["engines"]
    assert row["dispatch_id"] is None
    assert (row["stage"], row["pid"], row["identity"]) == ("review", 123, "matched")
    assert row["classification"] == "live" and row["progress_at"] == 1000
    assert row["source_health"]["completion"] == "not_checked"


@pytest.mark.parametrize("corrupt", ["[" * 2000, None], ids=["deep", "non-finite"])
def test_bad_loop_record_cannot_break_engine_json(tmp_path, corrupt):
    state = tmp_path / ".tick-state"
    state.mkdir()
    record = {"schema_version": 1, "invocation_id": "abc", "pid": 1, "recorded_at": 2,
              "process_start_time": 1, "host": "remote", "scope": {"mode": "full", "targets": []},
              "extra": float("nan")}
    (state / "loop.json").write_text(corrupt or json.dumps(record))
    result = tick.engine_progress_snapshot(str(tmp_path))
    assert result["source_health"]["status"] == "empty"
    assert result["loop_process"]["record_present"] is True
    assert result["loop_process"]["reason"] == "record_malformed"
    json.dumps(result, allow_nan=False)


# --- Helpers ---


def write_capture_envelope(tmp_path, marker):
    marker["report_protocol_version"] = tick.pipeline.review_reports.VERSION
    (tmp_path / "completion.json").write_text(json.dumps({
        "dispatch_id": marker["dispatch_id"], "wrapper_pid": 123, "start_time": 1000,
        "exit_status": 0, "result_valid": True, "validation_reason": "",
        "report_protocol_version": marker["report_protocol_version"], "result_captured": True,
    }))
