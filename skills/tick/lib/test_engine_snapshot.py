"""Versioned engine observations use the same evidence as harvest and status."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from unittest import mock

import pytest
import tick
from conftest import comment_pages, writer_fields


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
    marker.update(writer_fields(stage))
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
    marker.update(writer_fields(stage))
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
        marker.update(stage="fix", pre_label="ai:changes-requested", **writer_fields("fix"))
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


@pytest.mark.parametrize("payload", [b"{", b"[" * 100_000], ids=["syntax", "deep"])
def test_missing_optional_artifacts_are_distinct_from_corrupt_envelope(tmp_path, marker, monkeypatch, payload):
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
    (worktree / "completion.json").write_bytes(payload)
    snapshot = tick.engine_progress_snapshot(str(tmp_path))
    assert snapshot["source_health"]["status"] == "degraded"
    row, = snapshot["engines"]
    assert row["source_health"]["completion"] == "malformed"
    try:
        expected = tick._classify_marker(str(worktree), marker, result_file="review.json")[0]
    except tick._UnreadableCompletion as exc:
        assert isinstance(exc.__cause__, RecursionError)
        assert payload != b"{"  # Only deep input can exhaust the decoder stack.
        expected = None
    assert row["classification"] == expected
    assert row["label"] == "?"


@pytest.mark.parametrize("payload", [
    pytest.param(b"\xff", id="encoding"),
    pytest.param(b'{"count":' + b"9" * 5000 + b'}', id="integer-limit"),
    pytest.param(None, id="nested"),
])
@pytest.mark.parametrize("mode", ["queue", "held", "admission", "deadline", "stall", "pickup"])
def test_completion_decoder_failure_stays_with_its_reviewer(
    tmp_path, marker, monkeypatch, recursive_json, payload, mode,
):
    if payload is None:
        payload = recursive_json.encode()
    monkeypatch.setattr(tick, "WT_ROOT", str(tmp_path))
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000 if pid == 456 else None)
    monkeypatch.setattr(tick.process_control, "pid_is_alive", lambda pid: pid == 456)
    monkeypatch.setattr(tick.process_control, "pgid_is_alive", lambda pgid: pgid == 456)
    for number in (7, 8):
        directory = tmp_path / f"pr-{number}"
        directory.mkdir()
        record = dict(marker, dispatch_id=f"review-{number}", pr_number=number, deadline=9999999999)
        if number == 8 and mode == "deadline":
            record.update(pid=456, pgid=456)
        else:
            write_capture_envelope(directory, record)
            (directory / "review.json").write_text("{}")
        assert tick.pipeline.valid_marker(record, expected_pr=number)
        (directory / "dispatch.json").write_text(json.dumps(record))
    bad = tmp_path / "pr-7"
    completed = bad / "completion.json"
    good = completed.read_bytes()
    completed.write_bytes(payload)
    dispatch = (bad / "dispatch.json").read_bytes()

    def text(*args):
        if args[1] == "list":
            return "7\n8"
        return "CLOSED" if mode == "held" and args[2] == "7" else "OPEN"

    def view(*args):
        if args[:2] == ("api", "graphql"):
            return comment_pages([])
        labels = ["ai:reviewing"]
        if mode == "held" and args[2] == "7":
            labels.append("ai:needs-human-decision")
        return {"state": text(*args), "labels": [{"name": name} for name in labels]}

    monkeypatch.setattr(tick, "gh_text", text)
    monkeypatch.setattr(tick, "gh_json", view)
    monkeypatch.setattr(tick, "gh", lambda *a: pytest.fail("unexpected workflow write"))
    if mode == "pickup":
        assert tick._existing_marker_blocks_dispatch(
            str(bad), entity="pr", number=7, stage="review", pre_label="ai:implemented",
        )
    elif mode == "admission":
        result = tick.can_dispatch_now(max_in_flight=2)
        assert not result.can_dispatch and result.reason == "admission_error"
        assert tick._compute_post_dispatch_state(("pr", 8))[0] is None
    elif mode == "deadline":
        assert tick._nearest_actionable_engine_deadline() == 9999999999
    elif mode == "stall":
        assert tick._stalled_engine_identity(str(bad), json.loads(dispatch)) is None
    else:
        decisions, ok = tick.reconcile_engine(tick._REVIEWER_CONFIG, None, None)
        assert ok
        assert [(d["pr_number"], d["action"]) for d in decisions] == [(7, "leave"), (8, "harvest")]
        assert not decisions[0]["kill"]
    assert completed.read_bytes() == payload and (bad / "dispatch.json").read_bytes() == dispatch
    completed.write_bytes(good)
    assert tick.can_dispatch_now(max_in_flight=2).can_dispatch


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
    original = json.loads

    def read_then_replace(raw, **kwargs):
        parsed = original(raw, **kwargs)
        if parsed == marker:
            replacement.replace(path)
        return parsed

    monkeypatch.setattr(json, "loads", read_then_replace)
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000)
    row, = tick.engine_progress_snapshot(str(tmp_path))["engines"]
    assert not replacement.exists()
    assert (row["dispatch_id"], row["marker_mtime"]) == ("review-7", 1234)


@pytest.mark.parametrize("conflict", ['"pid":998', '"start_time":NaN'])
def test_ambiguous_marker_cannot_supply_identity_or_silence(tmp_path, marker, monkeypatch, conflict):
    path = tmp_path / "pr-7"
    path.mkdir()
    (path / "dispatch.json").write_text("{" + conflict + "," + json.dumps(marker)[1:])
    probe = mock.Mock(return_value=1000)
    monkeypatch.setattr(tick.process_control, "get_process_start_time", probe)
    monkeypatch.setattr(tick.time, "time", lambda: 1300)
    snapshot = tick.engine_progress_snapshot(str(tmp_path))
    row, = snapshot["engines"]
    assert snapshot["source_health"]["status"] == "degraded"
    assert row["source_health"]["marker"] == "malformed" and row["label"] == "?"
    assert row["marker_mtime"] is not None and row["name"] == "pr-7"
    assert row["pid"] is row["identity"] is row["classification"] is row["progress_at"] is None
    probe.assert_not_called()
    # The advisory text path still uses the ordinary dispatch marker reader.
    assert tick.engine_progress_report(str(tmp_path)) == [("pr-7", "STALLED-5m")]


@pytest.mark.parametrize("field", ["start_time", "deadline"])
@pytest.mark.parametrize("value", [-0.5, 253402300800, 10**13])
def test_invalid_marker_clock_cannot_supply_identity_or_silence(tmp_path, marker, monkeypatch, field, value):
    probe = mock.Mock(return_value=1000)
    monkeypatch.setattr(tick.process_control, "get_process_start_time", probe)
    marker[field] = value
    read = tick._MarkerRead(str(tmp_path / "pr-7"), marker, "ok", 1.5)
    row = tick._engine_snapshot_row(read, 1300)
    assert row["source_health"]["marker"] == "malformed"
    assert row["marker_mtime"] == 1.5 and row["label"] == "?"
    assert row["deadline"] is row["start_time"] is row["progress_at"] is None
    assert row["identity"] is row["classification"] is None
    probe.assert_not_called()


@pytest.mark.parametrize("source", ["marker_mtime", "heartbeat"])
def test_invalid_file_clock_preserves_independent_observations(tmp_path, marker, monkeypatch, source):
    monkeypatch.setattr(tick.time, "time", lambda: 1300)
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000)
    worktree = tmp_path / "pr-7"
    worktree.mkdir()
    path = worktree / "dispatch.json"
    path.write_text(json.dumps(marker))
    if source == "heartbeat":
        path = worktree / "heartbeat"
        path.touch()
    os.utime(path, (-1, -1))
    snapshot = tick.engine_progress_snapshot(str(tmp_path))
    row, = snapshot["engines"]
    assert snapshot["source_health"]["status"] == "degraded"
    assert row["source_health"][source] == "malformed"
    assert row["source_health"]["marker"] == "ok" and row["identity"] == "matched"
    assert row["classification"] == "live"
    if source == "marker_mtime":
        assert row["marker_mtime"] is None and row["progress_at"] == 1000
    else:
        assert row["marker_mtime"] is not None and row["label"] == "?"
        assert row["progress_at"] is row["progress_age_seconds"] is row["progress_source"] is None


def test_snapshot_clock_limits_preserve_fractional_times_and_long_durations(tmp_path, marker, monkeypatch):
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 0)
    marker.update(start_time=0, deadline=253402300799.5, stall_seconds=10**13)
    read = tick._MarkerRead(str(tmp_path / "pr-7"), marker, "ok", 0)
    row = tick._engine_snapshot_row(read, 1300)
    assert row["source_health"]["marker"] == row["source_health"]["marker_mtime"] == "ok"
    assert row["start_time"] == row["marker_mtime"] == row["progress_at"] == 0
    assert row["deadline"] == marker["deadline"]
    assert row["effective_threshold_seconds"] == 10**13 + 120


@pytest.mark.parametrize("key", ["stall_seconds", "stall_startup_grace_seconds"])
def test_extreme_threshold_cannot_prevent_other_engine_observations(
    tmp_path, marker, monkeypatch, capsys, key,
):
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000)
    for n in (7, 8):
        path = tmp_path / f"pr-{n}"
        path.mkdir()
        record = dict(marker, pr_number=n)
        if n == 7:
            # Each operand parses, but adding them can exceed the interpreter's
            # digit limit when the snapshot serializes the startup threshold.
            record[key] = 10 ** min(sys.get_int_max_str_digits() or 4300, 4300) - 1
        (path / "dispatch.json").write_text(json.dumps(record))
    assert tick._cmd_engine_progress(["--wt-root", str(tmp_path), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    bad, good = result["engines"]
    assert result["source_health"]["status"] == "degraded"
    assert bad["source_health"]["marker"] == "malformed"
    assert bad["effective_threshold_seconds"] is None and bad["label"] == "?"
    assert good["effective_threshold_seconds"] == 180


@pytest.mark.parametrize("conflict", ['"exit_status":1', '"dispatch_id":"other"', '"start_time":1e400'])
def test_ambiguous_envelope_exposes_damage_alongside_harvest_verdict(
    tmp_path, marker, monkeypatch, conflict,
):
    path = tmp_path / "pr-7"
    path.mkdir()
    write_capture_envelope(path, marker)
    (path / "dispatch.json").write_text(json.dumps(marker))
    (path / "review.json").touch()
    envelope = path / "completion.json"
    envelope.write_text("{" + conflict + "," + envelope.read_text()[1:])
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000)
    harvest = tick._classify_marker(str(path), marker, result_file="review.json")
    snapshot = tick.engine_progress_snapshot(str(tmp_path))
    row, = snapshot["engines"]
    assert (row["classification"], row["identity"]) == harvest[:2] == ("complete", "matched")
    assert row["source_health"]["result"] == "ok"
    assert row["source_health"]["completion"] == "malformed" and row["label"] == "?"
    assert snapshot["source_health"]["status"] == "degraded"


def test_extra_json_checks_cannot_cancel_a_harvest_decision(tmp_path, marker, monkeypatch):
    path = tmp_path / "pr-7"
    path.mkdir()
    write_capture_envelope(path, marker)
    (path / "dispatch.json").write_text(json.dumps(marker))
    (path / "review.json").touch()
    payload = (path / "completion.json").read_text()
    original = json.loads

    def decode(raw, **kwargs):
        # On Python 3.11 a decoder hook can exhaust the stack before the
        # ordinary decoder. Only the latter determines whether harvest decides.
        if raw == payload and kwargs.get("object_pairs_hook"):
            raise RecursionError
        return original(raw, **kwargs)

    monkeypatch.setattr(json, "loads", decode)
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000)
    harvest = tick._classify_marker(str(path), marker, result_file="review.json")
    row, = tick.engine_progress_snapshot(str(tmp_path))["engines"]
    assert row["classification"] == harvest[0] == "complete"
    assert row["source_health"]["completion"] == "malformed" and row["label"] == "?"


def test_duplicate_json_option_does_not_become_the_worktree_path(capsys):
    assert tick._cmd_engine_progress(["--json", "--wt-root", "--json"]) == 2
    assert not capsys.readouterr().out


@pytest.mark.parametrize("payload,error", [
    (b"\xff", UnicodeDecodeError),
    (None, RecursionError),
], ids=["invalid-utf8", "decoder-recursion"])
def test_unparseable_envelope_does_not_relax_harvest_or_stop_observation(
    tmp_path, marker, monkeypatch, recursive_json, payload, error,
):
    if payload is None:
        payload = recursive_json.encode()
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1000)
    path = tmp_path / "pr-7"
    path.mkdir()
    marker["report_protocol_version"] = tick.pipeline.review_reports.VERSION
    (path / "dispatch.json").write_text(json.dumps(marker))
    (path / "completion.json").write_bytes(payload)
    (path / "review.json").touch()
    with pytest.raises(tick._UnreadableCompletion) as raised:
        tick._classify_marker(str(path), marker, result_file="review.json")
    assert isinstance(raised.value.__cause__, error)
    assert str(path / "completion.json") in str(raised.value)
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


@pytest.mark.parametrize("conflict", ['"pid":998', '"extension":{"n":0,"n":1}', '"extension":1e400'])
def test_malformed_loop_identity_is_never_probed(tmp_path, monkeypatch, conflict):
    state = tmp_path / ".tick-state"
    state.mkdir()
    record = {"schema_version": 1, "invocation_id": "abc", "pid": 123, "recorded_at": 2,
              "process_start_time": 1, "host": tick.platform.node(), "scope": {"mode": "full", "targets": []}}
    (state / "loop.json").write_text("{" + conflict + "," + json.dumps(record)[1:])
    probe = mock.Mock(return_value="R")
    monkeypatch.setattr(tick.process_control, "get_process_state", probe)
    monkeypatch.setattr(tick.process_control, "get_process_start_time", lambda pid: 1)
    loop = tick.engine_progress_snapshot(str(tmp_path))["loop_process"]
    assert loop["record_present"] is True and loop["record"] is None
    assert (loop["state"], loop["reason"]) == ("unavailable", "record_malformed")
    assert loop["source_health"] == {"record": "malformed", "process": "not_checked"}
    probe.assert_not_called()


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
