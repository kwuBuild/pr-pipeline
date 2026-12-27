"""A damaged marker blocks unsafe writes while healthy work remains visible."""

import json
import os
from pathlib import Path
from unittest import mock

import pipeline
import pytest
import tick
from conftest import fixer_harvest_marker, fixer_result


@pytest.fixture(params=[
    pytest.param(b"{", id="truncated"),
    pytest.param(b"\xff", id="non-utf8"),
    pytest.param(b'{"pid":' + b"1" * 5000 + b'}', id="integer-limit"),
    pytest.param(b"[" * 20_000 + b"]" * 20_000, id="deeply-nested"),
])
def damaged_dispatch(request, tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "WT_ROOT", str(tmp_path))
    work = tmp_path / "pr-7"
    work.mkdir()
    path = work / "dispatch.json"
    path.write_bytes(request.param)
    return path


def test_unreadable_dispatch_is_logged_at_startup(damaged_dispatch, tmp_path):
    log = mock.Mock()
    tick._surface_retained_scratch_dirs(str(tmp_path), log)
    record = log.log.call_args.kwargs
    assert record["action"] == "retained_scratch" and record["reason"] == "corrupt dispatch marker"
    assert record["details"]["wt_dir"] == str(damaged_dispatch.parent)


def test_startup_does_not_open_a_nonfile_dispatch(tmp_path, monkeypatch):
    # A FIFO at this path could block every tick, including unrelated targets.
    (tmp_path / "pr-7" / "dispatch.json").mkdir(parents=True)
    read = mock.Mock()
    monkeypatch.setattr(tick.publication, "read", read)
    log = mock.Mock()
    tick._surface_retained_scratch_dirs(str(tmp_path), log)
    read.assert_not_called()
    assert log.log.call_args.kwargs["reason"] == "no dispatch marker"


def test_watcher_skips_nonfile_dispatch_without_opening_it(tmp_path, monkeypatch):
    work = tmp_path / "pr-7"
    work.mkdir()
    os.mkfifo(work / "dispatch.json")
    # Fail immediately if a read would wait for a writer on this pipe.
    monkeypatch.setattr(tick, "open", mock.Mock(side_effect=AssertionError("opened FIFO")), raising=False)
    assert list(tick._iter_dispatch_markers(str(tmp_path))) == []
    assert list(tick._dispatch_marker_reads(str(tmp_path), metadata=True)) == [
        tick._MarkerRead(str(work), None, "unreadable"),
    ]


def test_unreadable_dispatch_blocks_admission(damaged_dispatch):
    admission = tick.can_dispatch_now(max_in_flight=3)
    assert not admission.can_dispatch and admission.reason == "admission_error"
    assert str(damaged_dispatch) in admission.detail


def test_unreadable_dispatch_does_not_hide_other_deadlines(damaged_dispatch, tmp_path, monkeypatch):
    other = tmp_path / "pr-12"
    other.mkdir()
    (other / "dispatch.json").write_text(fixer_harvest_marker(deadline=1234))
    monkeypatch.setattr(tick, "_classify_marker", lambda *a, **k: ("live", "matched", True))
    assert tick._nearest_actionable_engine_deadline() == 1234


def test_unreadable_dispatch_does_not_stop_the_watcher(damaged_dispatch, tmp_path):
    other = tmp_path / "pr-12"
    other.mkdir()
    (other / "dispatch.json").write_text(fixer_harvest_marker())
    assert [path for path, _ in tick._iter_dispatch_markers()] == [str(other)]
    snapshot = {read.wt_dir: read.status for read in tick._dispatch_marker_reads(str(tmp_path), metadata=True)}
    assert snapshot == {str(damaged_dispatch.parent): "malformed", str(other): "ok"}


@pytest.mark.parametrize("held", [False, True])
def test_unreadable_dispatch_retains_closed_fixer(damaged_dispatch, held, monkeypatch):
    labels = [{"name": pipeline.LABEL_NEEDS_HUMAN}] if held else []
    monkeypatch.setattr(tick, "gh_text", lambda *a: "CLOSED")
    monkeypatch.setattr(tick, "gh_json", lambda *a: {"state": "CLOSED", "labels": labels})
    attempts = mock.Mock()
    result = tick._reconcile_one(7, str(damaged_dispatch.parent), tick._FIXER_CONFIG, None, attempts=attempts)
    assert result["identity"] == "corrupt" and not result["kill"]
    assert damaged_dispatch.exists()
    attempts.clear.assert_not_called()


def test_unreadable_dispatch_preserves_existing_fixer_evidence(damaged_dispatch, monkeypatch):
    work = damaged_dispatch.parent
    result = work / "result.json"
    result.write_text(fixer_result())
    mutation = mock.Mock()
    monkeypatch.setattr(tick, "gh", mutation)
    assert tick._existing_marker_blocks_dispatch(
        str(work), entity="pr", number=7, stage="fix", pre_label=pipeline.LABEL_CHANGES_REQUESTED,
    )
    mutation.assert_not_called()
    assert damaged_dispatch.exists() and result.read_text() == fixer_result()


def test_unreadable_dispatch_cannot_identify_a_successor(damaged_dispatch):
    assert tick._read_dispatch_id(str(damaged_dispatch.parent)) == "unknown"


def test_unreadable_dispatch_cannot_publish_a_review(damaged_dispatch, tmp_path, monkeypatch):
    read = mock.Mock()
    monkeypatch.setattr(tick, "gh_json", read)
    tick._harvest_one_reviewer({"pr_number": 7}, str(tmp_path))
    read.assert_not_called()
    assert damaged_dispatch.exists()


def test_marker_validation_cli_rejects_unreadable_dispatch(damaged_dispatch, capsys):
    assert pipeline.main(["validate-marker", "--dispatch", str(damaged_dispatch)]) == 0
    assert json.loads(capsys.readouterr().out) == {"valid": False}


def test_unreadable_terminal_record_stays_pending(damaged_dispatch, tmp_path):
    record = Path(tick._terminal_intent_path(str(tmp_path), "pr", 7))
    record.parent.mkdir()
    record.write_bytes(damaged_dispatch.read_bytes())
    # The decoder can return a deep array or reject it at its recursion
    # limit. Neither outcome supplies a usable terminal decision.
    present, raw = tick._read_terminal_intent_record(str(tmp_path), "pr", 7)
    assert present and tick._parse_terminal_intent(raw) is None
    assert not tick._update_terminal_intent(str(tmp_path), "pr", 7, phase="relabeled")
    assert record.read_bytes() == damaged_dispatch.read_bytes()


@pytest.mark.parametrize("field", [
    "stage", "engine", "pre_label", "state", "pid", "pgid", "start_time", "deadline",
])
def test_unusable_marker_fields_do_not_grant_or_interrupt_custody(field):
    marker = json.loads(fixer_harvest_marker())
    if field == "state":
        for key in ("pid", "pgid", "start_time"):
            del marker[key]
    marker[field] = [] if field in ("stage", "engine", "pre_label", "state") else 10**400
    assert not pipeline.valid_marker(marker)
    assert not pipeline.valid_marker_observation(marker)


@pytest.mark.parametrize("field", ["pid", "pgid", "start_time"])
def test_closed_fixer_keeps_marker_when_process_fields_are_unusable(tmp_path, monkeypatch, field):
    marker = json.loads(fixer_harvest_marker(pr_number=7))
    marker[field] = 10**400
    wt = tmp_path / "pr-7"
    wt.mkdir()
    path = wt / "dispatch.json"
    path.write_text(json.dumps(marker))
    monkeypatch.setattr(tick, "gh_text", lambda *args: "CLOSED")
    monkeypatch.setattr(tick, "gh_json", lambda *args: {"state": "CLOSED", "labels": []})
    probe = mock.Mock(return_value=None)
    monkeypatch.setattr(tick.process_control, "get_process_start_time", probe)
    monkeypatch.setattr(tick.process_control, "pid_is_alive", lambda pid: False)
    monkeypatch.setattr(tick.process_control, "pgid_is_alive", lambda pgid: False)
    attempts = mock.Mock()
    result = tick._reconcile_one(7, str(wt), tick._FIXER_CONFIG, None, attempts=attempts)
    probe.assert_not_called()
    assert result["identity"] == "corrupt" and not result["kill"]
    assert json.loads(path.read_text()) == marker
    attempts.clear.assert_not_called()


@pytest.mark.parametrize("field", ["stage", "pid", "pgid", "start_time", "deadline"])
def test_watcher_continues_to_next_completion_with_damaged_process_data(
    tmp_path, monkeypatch, field,
):
    monkeypatch.setattr(tick, "WT_ROOT", str(tmp_path))
    marker = json.loads(fixer_harvest_marker(pr_number=7, dispatch_id="bad"))
    marker[field] = [] if field == "stage" else 10**400
    bad, other = tmp_path / "pr-7", tmp_path / "pr-8"
    bad.mkdir()
    other.mkdir()
    good = json.loads(fixer_harvest_marker(pr_number=8, dispatch_id="good"))
    monkeypatch.setattr(tick, "_iter_dispatch_markers", lambda: iter([(str(bad), marker), (str(other), good)]))
    monkeypatch.setattr(tick.process_control, "pid_is_alive", lambda pid: False)
    monkeypatch.setattr(tick.process_control, "pgid_is_alive", lambda pgid: False)
    seen = set()
    assert tick._scan_finished_engines(seen)
    assert seen == {"good"}
    assert tick._engine_progress(str(bad), marker) is None


def test_overflowing_deadline_still_counts_as_live_in_classification(tmp_path, capsys):
    dispatch = tmp_path / "dispatch.json"
    dispatch.write_text(json.dumps({"deadline": 10**400}))
    assert pipeline.main([
        "classify-dispatch", "--dispatch", str(dispatch), "--now", "10",
        "--pid-alive", "1", "--result-exists", "0",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "live"
