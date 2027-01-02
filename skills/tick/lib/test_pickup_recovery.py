"""Pickup response loss at the public tick entry point, with real engine groups."""

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import process_control
import pytest
import tick
from process_control import pgid_is_alive

from test_smoke_loop import (cadence_lines, edits, exists_pid, group_gone, launches,
                             smoke_repo, tick_entries, wait_for)


STAGES = {
    "review": ("pr", "ai:revised", "ai:reviewing"),
    "implement": ("issue", "ai:available", "ai:implementing"),
    "fix": ("pr", "ai:changes-requested", "ai:fixing"),
}


@pytest.fixture
def pickup(smoke_repo):
    repo, env = smoke_repo
    gh = repo.parent / "bin/gh"
    source = gh.read_text()
    edit = 'elif a[:2] == [kind, "edit"]:'
    assert source.count(edit) == 1
    gh.write_text(source.replace(edit, edit + EDIT)
                  .replace('if (root / "live-body").exists():', READ + '\nif (root / "live-body").exists():'))
    return repo, env


@pytest.mark.parametrize("stage", STAGES)
def test_missing_first_pickup_record_prevents_launch_and_reversal(pickup, stage):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="success", OTHER_LABEL=busy)
    label = repo / "label"
    label.write_text(pre)
    inject_controller(repo, env, """
        replace = os.replace
        def deny_first_record(src, dest):
            if Path(dest).name.startswith("pickup-") and not Path(dest).exists():
                Path("denied").touch()
                Path("label").write_text(os.environ["OTHER_LABEL"])
                raise PermissionError("cannot persist pickup")
            return replace(src, dest)
        os.replace = deny_first_record
    """)
    run_tick(repo, env, False)
    assert (repo / "denied").exists()
    assert not launches(repo) and not edits(repo, kind)
    assert not (repo / f".claude/worktrees/{kind}-7/dispatch.json").exists()
    if stage == "fix":
        assert not (repo / ".claude/worktrees/.tick-state/publication/fix-7.json").exists()
    del env["PYTHONPATH"]
    run_tick(repo, env, False)
    assert label.read_text() == busy and not edits(repo, kind)
    assert not launches(repo) and not (repo / "posted-comment.md").exists()


@pytest.mark.parametrize("read", ["state", "open", "closed"])
@pytest.mark.parametrize("args", [[], ["--only", "pr:7"]])
def test_unavailable_peer_does_not_skip_pickup_deadline(pickup, read, args):
    repo, env = pickup
    env.update(LOOP_TEST_STAGE="review", PICKUP="interrupt")
    label = repo / "label"
    label.write_text("ai:revised")
    run_tick(repo, env, False)
    first, = launches(repo)
    request = repo / ".claude/worktrees/.tick-state/pickup-pr-7.json"
    saved = request.read_bytes()
    label.write_text("ai:reviewing")
    (repo / "block-history").touch()
    env.update(PICKUP="success", OBSERVE=read)

    # Reconciliation sees PR 6 before the unresolved worker on PR 7.
    gh = repo.parent / "bin/gh"
    before = 'if (root / "live-body").exists():'
    gh.write_text(gh.read_text().replace(before, """
if a[:2] == ["pr", "list"] and "ai:reviewing" in a and fields == ["number"] and ".[].number" in a:
    print("6")
    print("7")
    sys.exit(0)
if a[:3] == ["pr", "view", "6"] and fields == ["state"]:
    print("CLOSED" if os.environ["OBSERVE"] == "closed" else "OPEN")
    sys.exit(0)
""" + before))
    inject_controller(repo, env, """
        import subprocess
        now = time.time
        time.time = lambda: now() + 86400
        run = subprocess.run
        def fail_read(argv, *args, **kwargs):
            fields = "state" if os.environ["OBSERVE"] == "state" else "labels"
            if (argv[:4] == ["gh", "pr", "view", "6"] and "--json" in argv
                    and argv[argv.index("--json") + 1] == fields):
                Path("denied").touch()
                raise BlockingIOError(11, "temporarily unavailable", "gh")
            return run(argv, *args, **kwargs)
        subprocess.run = fail_read
    """)
    run_tick(repo, env, False, args=args)
    assert (repo / "denied").exists()
    assert group_gone(first["pgid"]) and launches(repo) == [first]
    assert request.read_bytes() == saved and label.read_text() == "ai:reviewing"
    assert edits(repo, "pr") == [("ai:revised", "ai:reviewing")]
    assert any(e["action"] == "pickup_timeout" for e in tick_entries(repo))


@pytest.mark.parametrize("retained", [False, True])
def test_interrupted_pickup_reservation_cannot_adopt_another_review(pickup, retained):
    repo, env = pickup
    env.update(LOOP_TEST_STAGE="review", PICKUP="success", RETAIN=str(int(retained)))
    label = repo / "label"
    label.write_text("ai:revised")
    root = repo / ".claude/worktrees"
    guard = root / ".tick-state/pickup-pr-7.json"
    inject_controller(repo, env, """
        replace = os.replace
        def deny_binding(src, dest):
            if Path(dest).name == "pickup-pr-7.json" and "attempt" in json.loads(Path(src).read_text()):
                end = time.monotonic() + 15
                while not Path("engine-started").exists():
                    assert time.monotonic() < end
                    time.sleep(.02)
                Path("label").write_text("ai:reviewing")
                Path("denied").touch()
                if os.environ["RETAIN"] == "1":
                    sys.modules["__main__"]._archive_and_cleanup_scratch = lambda **kwargs: False
                raise PermissionError("cannot bind the process to the request")
            return replace(src, dest)
        os.replace = deny_binding
    """)
    run_tick(repo, env, False)
    first, = launches(repo)
    assert (repo / "denied").exists()
    assert group_gone(first["pgid"])
    assert guard.exists() is retained
    assert (root / "pr-7/dispatch.json").exists() is retained
    del env["PYTHONPATH"]
    run_tick(repo, env, False)
    assert launches(repo) == [first]
    assert guard.exists() is retained and label.read_text() == "ai:reviewing"
    assert not edits(repo, "pr") and not (repo / "posted-comment.md").exists()
    assert (root / "7-attempts").read_text() == "1"
    if retained:
        # The original owner returns. Finish the same rollback without a second charge.
        label.write_text("ai:revised")
        (repo / "engine-started").unlink()
        run_tick(repo, env, False)
        assert len(launches(repo)) == 2 and not guard.exists()
        assert (root / "7-attempts").read_text() == "1"
        assert edits(repo, "pr") == [("ai:revised", "ai:reviewing")]


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("record", ["request", "marker"])
def test_unrecorded_starts_reach_the_attempt_limit(pickup, stage, record):
    repo, env = pickup
    kind, pre, _ = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="success", DENY=record)
    (repo / "label").write_text(pre)
    root = repo / ".claude/worktrees"
    inject_controller(repo, env, DENY_RECORD)
    for count in (1, 2, 3, 3):
        run_tick(repo, env, False)
        assert len(launches(repo)) == count
        assert attempt_counter(root, kind).read_text() == str(count)
        assert all(group_gone(call["pgid"]) for call in launches(repo))
        assert (root / f".tick-state/pickup-{kind}-7.json").exists() == (count == 3)
    assert not edits(repo, kind) and (repo / "label").read_text() == pre
    assert len(list((root / ".harvest-evidence").glob(f"{kind}-7-*/scratch"))) == 2
    assert any(e["action"] == "pickup_exhausted" for e in tick_entries(repo))


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("record", ["request", "marker"])
def test_uncounted_start_keeps_guard_until_charged(pickup, stage, record):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="success", DENY=record)
    (repo / "label").write_text(pre)
    root = repo / ".claude/worktrees"
    guard = root / f".tick-state/pickup-{kind}-7.json"
    counter = attempt_counter(root, kind)
    inject_controller(repo, env, DENY_RECORD + """
        record = os.replace
        def deny_counter(src, dest):
            if Path(dest).name.endswith("-attempts"):
                raise PermissionError("cannot persist attempt")
            return record(src, dest)
        os.replace = deny_counter
    """)
    for _ in range(2):
        run_tick(repo, env, False)
        first, = launches(repo)
        assert group_gone(first["pgid"])
        assert guard.exists() and not counter.exists()
        assert (root / f"{kind}-7/dispatch.json").exists()
        pending = [e for e in tick_entries(repo) if e["action"] == "pickup_pending"]
        assert pending and "cannot persist attempt" in pending[-1]["reason"]
    del env["PYTHONPATH"]
    if record == "marker" and stage != "review":
        saved = json.loads(guard.read_text())
        assert saved["stopped"] and saved["charge"] == 1
        # A launching lease alone cannot prove a stop. A different
        # dispatch cannot consume this one's charge.
        unproved = dict(saved)
        del unproved["stopped"]
        for invalid in (unproved, {**saved, "reserved": "another-launch"}):
            guard.write_text(json.dumps(invalid))
            run_tick(repo, env, False)
            assert launches(repo) == [first] and not counter.exists()
            assert not edits(repo, kind) and json.loads(guard.read_text()) == invalid
        guard.write_text(json.dumps(saved))
    run_tick(repo, env, False)
    assert len(launches(repo)) == 2 and counter.read_text() == "1"
    assert not guard.exists() and edits(repo, kind) == [(pre, busy)]
    assert len(list((root / ".harvest-evidence").glob(f"{kind}-7-*/scratch"))) == 1


def test_exhausted_stopped_launch_releases_slot_without_pid_marker(pickup):
    repo, env = pickup
    env.update(LOOP_TEST_STAGE="implement", PICKUP="success", DENY="marker")
    root = repo / ".claude/worktrees"
    guard = root / ".tick-state/pickup-issue-7.json"
    marker = root / "issue-7/dispatch.json"
    counter = attempt_counter(root, "issue")
    counter.write_text("2")
    (repo / "label").write_text("ai:available")
    inject_controller(repo, env, DENY_RECORD)
    run_tick(repo, env, False)
    first, = launches(repo)
    saved = json.loads(guard.read_text())
    assert group_gone(first["pgid"]) and saved["stopped"] and saved["charge"] == 3
    assert "pid" not in json.loads(marker.read_text())
    del env["PYTHONPATH"]
    for args in ([], ["--only", "#7"]):
        run_tick(repo, env, False, args=args)
        assert launches(repo) == [first] and not edits(repo, "issue")
        assert counter.read_text() == "3" and json.loads(guard.read_text()) == saved
        assert "in_flight=0" in (repo / "tick.stderr").read_text()
        assert any(e["action"] == "pickup_exhausted" for e in tick_entries(repo))


@pytest.mark.parametrize("failure", ["request", "unreadable", "marker", "replaced"])
def test_unconfirmed_stop_keeps_deadline_identity(pickup, failure):
    repo, env = pickup
    env.update(LOOP_TEST_STAGE="fix", PICKUP="success", DENY="request", FAULT=failure)
    (repo / "label").write_text("ai:changes-requested")
    root = repo / ".claude/worktrees"
    guard = root / ".tick-state/pickup-pr-7.json"
    inject_controller(repo, env, """
        replace = os.replace
        def fail_once(src, dest):
            name, key = ("dispatch.json", "pid") if os.environ["FAULT"] == "marker" else ("pickup-", "attempt")
            if (not Path("denied").exists() and Path(dest).name.startswith(name)
                    and key in json.loads(Path(src).read_text())):
                end = time.monotonic() + 15
                while not Path("engine-started").exists():
                    assert time.monotonic() < end
                    time.sleep(.02)
                Path("denied").touch()
                if os.environ["FAULT"] == "replaced":
                    path = Path(".claude/worktrees/pr-7/dispatch.json")
                    marker = dict(json.loads(path.read_text()), dispatch_id="another-owner")
                    path.write_text(json.dumps(marker))
                raise PermissionError("cannot save the launch")
            return replace(src, dest)
        os.replace = fail_once
        def unreadable(event, args):
            if (os.environ["FAULT"] == "unreadable" and event == "open" and str(args[0]).endswith("/dispatch.json")
                    and Path("denied").exists() and not Path("unreadable").exists()):
                Path("unreadable").touch()
                raise PermissionError("cannot reread the dispatch")
        sys.addaudithook(unreadable)
        killpg = os.killpg
        def refuse_signal(group, sig):
            if sig:
                raise PermissionError("cannot signal group")
            return killpg(group, sig)
        os.killpg = refuse_signal
    """)
    run_tick(repo, env, False)
    first, = launches(repo)
    assert not group_gone(first["pgid"]) and guard.exists()
    assert (repo / "denied").exists()
    marker = json.loads((root / "pr-7/dispatch.json").read_text())
    inject_controller(repo, env, """
        now = time.time
        time.time = lambda: now() + 86400
    """)
    for _ in range(2):
        run_tick(repo, env, False)
        assert group_gone(first["pgid"]) == (failure != "replaced") and launches(repo) == [first], marker
    if failure == "replaced":
        assert marker["dispatch_id"] == "another-owner" and guard.exists()
        return
    assert marker["pid"] == first["pgid"]
    assert guard.exists() and not (root / "7-attempts").exists()
    assert any(e["action"] == "pickup_timeout" for e in tick_entries(repo))


def test_interrupted_release_counts_start_once(pickup):
    repo, env = pickup
    env.update(LOOP_TEST_STAGE="implement", PICKUP="success", DENY="request")
    (repo / "label").write_text("ai:available")
    root = repo / ".claude/worktrees"
    guard = root / ".tick-state/pickup-issue-7.json"
    inject_controller(repo, env, DENY_RECORD + """
        def fail_release(event, args):
            if event == "os.remove" and Path(args[0]).name.startswith("pickup-"):
                raise PermissionError("cannot release reservation")
        sys.addaudithook(fail_release)
    """)
    run_tick(repo, env, False)
    first, = launches(repo)
    assert group_gone(first["pgid"]) and guard.exists() and not (root / "issue-7").exists()
    assert (root / "issue-7-attempts").read_text() == "1"
    del env["PYTHONPATH"]
    run_tick(repo, env, False)
    assert len(launches(repo)) == 2 and not guard.exists()
    assert (root / "issue-7-attempts").read_text() == "1"
    assert edits(repo, "issue") == [("ai:available", "ai:implementing")]


def test_damaged_counter_prevents_launch(pickup):
    repo, env = pickup
    env.update(LOOP_TEST_STAGE="review", PICKUP="success")
    (repo / "label").write_text("ai:revised")
    root = repo / ".claude/worktrees"
    root.mkdir(parents=True, exist_ok=True)
    (root / "7-attempts").write_text("damaged")
    run_tick(repo, env, False)
    assert not launches(repo) and not edits(repo, "pr")
    assert not (root / ".tick-state/pickup-pr-7.json").exists()
    assert any(e["action"] == "lease_write_failed" for e in tick_entries(repo))
    (root / "7-attempts").unlink()
    run_tick(repo, env, False)
    assert len(launches(repo)) == 1 and edits(repo, "pr") == [("ai:revised", "ai:reviewing")]


@pytest.mark.parametrize("stage,change", [
    ("review", "hold"), ("implement", "hold"), ("fix", "hold"), ("review", "list_error"),
    ("fix", "early"), ("review", "dispatch"), ("implement", "deadline"),
    ("fix", "identity"), ("implement", "reservation"), ("review", "missing_marker"),
])
def test_crash_before_binding_supervises_only_proven_worker(pickup, stage, change):
    repo, env = pickup
    kind, pre, _ = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="success")
    label = repo / "label"
    label.write_text(pre)
    root = repo / ".claude/worktrees"
    path = root / f"{kind}-7/dispatch.json"
    guard = root / f".tick-state/pickup-{kind}-7.json"
    inject_controller(repo, env, """
        replace = os.replace
        def crash_after_marker(src, dest):
            published = Path(dest).name == "dispatch.json" and "pid" in json.loads(Path(src).read_text())
            replace(src, dest)
            if published:
                end = time.monotonic() + 15
                while not Path("engine-started").exists():
                    assert time.monotonic() < end
                    time.sleep(.02)
                os._exit(71)
        os.replace = crash_after_marker
    """)
    run_tick(repo, env, False, expected_exit=71)
    first, = launches(repo)
    marker, reservation = json.loads(path.read_text()), json.loads(guard.read_text())
    assert marker["pid"] == marker["pgid"] == os.getpgid(first["pid"])
    assert reservation["reserved"] == marker["dispatch_id"]
    if change == "dispatch":
        path.write_text(json.dumps({**marker, "dispatch_id": "different"}))
    elif change == "deadline":
        path.write_text(json.dumps({**marker, "deadline": 1}))
    elif change == "identity":
        path.write_text(json.dumps({**marker, "start_time": marker["start_time"] - 500}))
    elif change == "reservation":
        guard.write_text(json.dumps({**reservation, "reserved": "different"}))
    elif change == "missing_marker":
        path.unlink()
    label.write_text("ai:needs-human-decision")
    env["CONFLICT"] = change
    inject_controller(repo, env, "" if change == "early" else """
        now = time.time
        time.time = lambda: now() + 86400
    """)
    saved = guard.read_bytes(), path.read_bytes() if path.exists() else None
    expired = change in ("hold", "list_error")
    for _ in range(2):
        run_tick(repo, env, False, expected_exit=1 if change == "list_error" else 0)
        assert group_gone(first["pgid"]) == expired
        assert (guard.read_bytes(), path.read_bytes() if path.exists() else None) == saved
        assert label.read_text() == "ai:needs-human-decision"
        assert launches(repo) == [first] and not edits(repo, kind)
        assert not list(root.glob("*-attempts"))
    actions = [e["action"] for e in tick_entries(repo)]
    assert actions.count("pickup_timeout") == expired and "pickup_pending" in actions


@pytest.mark.parametrize("stage", STAGES)
def test_marker_failure_leaves_competing_pickup(pickup, stage):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="success", OTHER_LABEL=busy)
    (repo / "label").write_text(pre)
    inject_controller(repo, env, """
        replace = os.replace
        def fail_marker(src, dest):
            if Path(dest).name == "dispatch.json" and "pid" in json.loads(Path(src).read_text()):
                Path("label").write_text(os.environ["OTHER_LABEL"])
                raise OSError("disk full")
            return replace(src, dest)
        os.replace = fail_marker
    """)
    run_tick(repo, env, False)
    assert any(e["action"] == "marker_publish_failed" for e in tick_entries(repo))
    assert edits(repo, kind) == []
    assert (repo / "label").read_text() == busy
    root = repo / ".claude/worktrees"
    assert not (root / f"{kind}-7").exists()
    assert list((root / ".harvest-evidence").glob(f"{kind}-7-*/scratch"))


@pytest.mark.parametrize("overlap", [True, False])
def test_reviewer_without_os_timestamp_preserves_controller_identity(pickup, overlap):
    repo, env = pickup
    env.update(LOOP_TEST_STAGE="review", PICKUP="interrupt", OVERLAP=str(int(overlap)))
    label = repo / "label"
    label.write_text("ai:revised")
    inject_controller(repo, env, """
        import subprocess
        start = subprocess.Popen.__init__
        def launch(self, argv, *args, **kwargs):
            if len(argv) > 1 and str(argv[1]).endswith("engine_wrapper.py"):
                kwargs["env"]["PYTHONPATH"] = os.environ["PYTHONPATH"]
                kwargs["env"]["OVERLAP"] = os.environ["OVERLAP"]
            return start(self, argv, *args, **kwargs)
        subprocess.Popen.__init__ = launch
    """)
    # Open the lease first, then let the controller rename its PID marker.
    # The wrapper still sees the lease through the older open file.
    with (repo.parent / "sitecustomize.py").open("a") as stream:
        stream.write(textwrap.dedent("""
            import builtins
            root = Path(os.environ["PYTHONPATH"])
            def wait_for_peer(name):
                end = time.monotonic() + 15
                while not (root / name).exists():
                    assert time.monotonic() < end
                    time.sleep(.01)
            if Path(sys.argv[0]).name == "engine_wrapper.py":
                def unavailable(event, args):
                    if ((event == "open" and str(args[0]) == f"/proc/{os.getpid()}/stat")
                            or (event == "subprocess.Popen" and args[0] == "ps")):
                        (root / "os-denied").touch()
                        raise PermissionError("cannot read wrapper start time")
                sys.addaudithook(unavailable)
                read = builtins.open
                def observe(path, *args, **kwargs):
                    if str(path).endswith("/dispatch.json"):
                        if os.environ["OVERLAP"] == "0":
                            wait_for_peer("controller")
                        saved = read(path, *args, **kwargs)
                        (root / "opened").touch()
                        wait_for_peer("controller")
                        return saved
                    return read(path, *args, **kwargs)
                builtins.open = observe
            if Path(sys.argv[0]).name == "tick.py":
                replace = os.replace
                def publish(src, dest):
                    if Path(dest).name == "dispatch.json" and "pid" in json.loads(Path(src).read_text()):
                        if os.environ["OVERLAP"] == "1":
                            wait_for_peer("opened")
                        replace(src, dest)
                        (root / "controller").write_bytes(Path(dest).read_bytes())
                        return
                    return replace(src, dest)
                os.replace = publish
        """))
    run_tick(repo, env, False)
    first, = launches(repo)
    assert (repo.parent / "os-denied").exists()
    marker = json.loads((repo / ".claude/worktrees/pr-7/dispatch.json").read_text())
    label.write_text("ai:needs-human-decision")
    env.update(PICKUP="success")
    inject_controller(repo, env, """
        now = time.time
        time.time = lambda: now() + 86400
    """)
    for _ in range(2):
        run_tick(repo, env, False)
        assert group_gone(first["pgid"]) and launches(repo) == [first]
        assert label.read_text() == "ai:needs-human-decision"
    assert marker == json.loads((repo.parent / "controller").read_text())
    assert any(e["action"] == "pickup_timeout" for e in tick_entries(repo))


@pytest.mark.parametrize("stage,conflict", [
    ("review", "hold"), ("fix", "head"), ("implement", "unreadable"), ("review", "list_error"),
    ("review", "before_deadline"), ("fix", "unbound"), ("implement", "unknown_group"),
    ("review", "missing_start"), ("review", "unreadable_start"),
])
def test_pending_pickup_supervises_deadline(pickup, stage, conflict):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="interrupt")
    label = repo / "label"
    label.write_text(pre)
    root = repo / ".claude/worktrees"
    path = root / f"{kind}-7/dispatch.json"
    request = root / f".tick-state/pickup-{kind}-7.json"
    if conflict in ("missing_start", "unreadable_start"):
        # The controller initially cannot read a timestamp. The wrapper can.
        if conflict == "unreadable_start":
            env.update(PICKUP="success", UNREADABLE_START="1")
        inject_controller(repo, env, """
            def unavailable(event, args):
                if (event == "open" and str(args[0]).endswith("dispatch.json")
                        and os.environ.get("UNREADABLE_START")):
                    frame = sys._getframe(1)
                    while frame:
                        if frame.f_code.co_name == "_reviewer_start":
                            Path("wrapper-denied").touch()
                            raise PermissionError("cannot read wrapper marker")
                        frame = frame.f_back
                if ((event == "open" and str(args[0]).startswith("/proc/") and str(args[0]).endswith("/stat"))
                        or (event == "subprocess.Popen" and args[0] == "ps")):
                    frame = sys._getframe(1)
                    while frame:
                        if frame.f_code.co_name == "_engine_start_time":
                            Path("time-denied").touch()
                            raise PermissionError("initial start time unavailable")
                        frame = frame.f_back
            sys.addaudithook(unavailable)
        """)
    run_tick(repo, env, False)
    first, = launches(repo)
    if conflict == "unreadable_start":
        assert (repo / "wrapper-denied").exists()
        assert not edits(repo, kind) and label.read_text() == pre
        assert any(e["action"] == "pickup_pending" for e in tick_entries(repo))
    if conflict in ("missing_start", "unreadable_start"):
        assert (repo / "time-denied").exists()
        marker = json.loads(path.read_text())
        actual = subprocess.check_output(
            [sys.executable, process_control.__file__, "get-start-time", "--pid", str(marker["pid"])],
            text=True,
        )
        assert marker["start_time"] == json.loads(actual)["start_time"]
    pending = request.read_bytes()
    env["PICKUP"] = "unreadable" if conflict == "unreadable" else "reject"
    if conflict == "head":
        (repo / "published-head").write_text("c" * 40)
    elif conflict != "unreadable":
        label.write_text("ai:needs-human-decision")
    if conflict == "unbound":
        marker = json.loads(path.read_text())
        marker["dispatch_id"] = "different"
        path.write_text(json.dumps(marker))
    if conflict != "before_deadline":
        env["CONFLICT"] = conflict
        inject_controller(repo, env, """
            now = time.time
            time.time = lambda: now() + 86400
            if os.environ["CONFLICT"] == "unknown_group":
                def unavailable(pid):
                    raise PermissionError("group unavailable")
                os.getpgid = unavailable
        """)
    expected, marker_bytes = label.read_text(), path.read_bytes()
    run_tick(repo, env, False, expected_exit=1 if conflict == "list_error" else 0)
    expected_edits = [] if conflict == "unreadable_start" else [(pre, busy)]
    assert launches(repo) == [first] and edits(repo, kind) == expected_edits
    assert label.read_text() == expected
    assert request.read_bytes() == pending and path.read_bytes() == marker_bytes
    assert not list(root.glob("*-attempts"))
    expired = conflict in ("hold", "head", "unreadable", "list_error", "missing_start", "unreadable_start")
    assert group_gone(first["pgid"]) == expired
    assert any(e["action"] == "pickup_timeout" for e in tick_entries(repo)) == expired


@pytest.mark.parametrize("stage,listing,args,expired", [
    ("implement", "review", ["#7"], True),
    ("review", "review", ["pr:7"], True),
    ("implement", "implement", [], True),
    ("fix", "fix", ["--only", "pr:7"], True),
    ("review", "review", ["pr:8"], False),
    ("fix", "review", [], False),
])
def test_enumeration_start_failure_supervises_pickups(pickup, stage, listing, args, expired):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="interrupt")
    (repo / "label").write_text(pre)
    run_tick(repo, env, False)
    first, = launches(repo)
    root = repo / ".claude/worktrees"
    marker = root / f"{kind}-7/dispatch.json"
    request = root / f".tick-state/pickup-{kind}-7.json"
    saved = marker.read_bytes(), request.read_bytes()
    env.update(PICKUP="success", LIST_LABEL=STAGES[listing][2])
    if expired or args == ["pr:8"]:
        env["OVERDUE"] = "1"
    inject_controller(repo, env, """
        if os.environ.get("OVERDUE"):
            now = time.time
            time.time = lambda: now() + 86400
        def refuse_list(event, args):
            if event == "subprocess.Popen" and args[0] == "gh":
                argv = args[1]
                if argv[2:4] == ["list", "--label"] and argv[4] == os.environ["LIST_LABEL"]:
                    Path("refused-list").touch()
                    raise BlockingIOError(11, "Resource temporarily unavailable")
        sys.addaudithook(refuse_list)
    """)
    run_tick(repo, env, False, expected_exit=1, args=args)
    assert (repo / "refused-list").exists()
    assert "stop=false" in cadence_lines(repo / "tick.stderr")[-1]
    assert any(e["action"] == "skip_reconcile_failed" for e in tick_entries(repo))
    assert launches(repo) == [first] and edits(repo, kind) == [(pre, busy)]
    assert (repo / "label").read_text() == pre and not list(root.glob("*-attempts"))
    assert (marker.read_bytes(), request.read_bytes()) == saved
    assert group_gone(first["pgid"]) == expired


def test_dispatch_enumeration_start_failure_blocks_launch(pickup):
    repo, env = pickup
    env.update(LOOP_TEST_STAGE="implement", PICKUP="success")
    (repo / "label").write_text("ai:available")
    inject_controller(repo, env, """
        def refuse_list(event, args):
            if event == "subprocess.Popen" and args[0] == "gh":
                argv = args[1]
                if argv[1:5] == ["issue", "list", "--label", "ai:implementing"] and "-q" not in argv:
                    raise PermissionError("could not enumerate in-flight issues")
        sys.addaudithook(refuse_list)
    """)
    run_tick(repo, env, False, expected_exit=2)
    assert "stop=false" in cadence_lines(repo / "tick.stderr")[-1]
    assert any(e["action"] == "skip_auth_labels_failed" for e in tick_entries(repo))
    assert not launches(repo) and not edits(repo, "issue")


@pytest.mark.parametrize("failure,worker", [
    (failure, worker) for failure in ("error", "malformed")
    for worker in ("overdue", "early", "unknown_group", "other_issue")
] + [("pr_state", "overdue")])
def test_issue_resolution_failure_supervises_only_named_pickup(pickup, failure, worker):
    repo, env = pickup
    env.update(LOOP_TEST_STAGE="implement", PICKUP="interrupt")
    label = repo / "label"
    label.write_text("ai:available")
    run_tick(repo, env, False)
    first, = launches(repo)
    root = repo / ".claude/worktrees"
    marker = root / "issue-7/dispatch.json"
    request = root / ".tick-state/pickup-issue-7.json"
    saved = marker.read_bytes(), request.read_bytes()
    env.update(PICKUP="success", RESOLUTION=failure, WORKER=worker)
    inject_controller(repo, env, """
        if os.environ["WORKER"] != "early":
            now = time.time
            time.time = lambda: now() + 86400
        if os.environ["WORKER"] == "unknown_group":
            def unavailable(pid):
                raise PermissionError("group unavailable")
            os.getpgid = unavailable
    """)
    calls = repo / "calls.jsonl"
    stopped = []
    for _ in range(2):
        offset = calls.stat().st_size
        target = "#8" if worker == "other_issue" else "#7"
        run_tick(repo, env, False, expected_exit=1, args=[target])
        assert "stop=false" in cadence_lines(repo / "tick.stderr")[-1]
        # Target resolution must be the last GitHub call. No harvest or
        # additional pickup read is safe after an incomplete scope lookup.
        last = json.loads(calls.read_bytes()[offset:].splitlines()[-1])
        if failure == "pr_state":
            assert last[:6] == ["gh", "pr", "view", "8", "--json", "state,number"]
        else:
            assert last[:6] == ["gh", "issue", "view", target[1:], "--json", "closedByPullRequestsReferences"]
        assert (marker.read_bytes(), request.read_bytes()) == saved
        assert not list(root.glob("*-attempts"))
        assert label.read_text() == "ai:available"
        assert launches(repo) == [first]
        assert edits(repo, "issue") == [("ai:available", "ai:implementing")]
        stopped.append(group_gone(first["pgid"]))
    assert stopped == [worker == "overdue"] * 2
    actions = [e["action"] for e in tick_entries(repo)]
    assert actions.count("target_resolution_failed") == 2
    assert actions.count("pickup_timeout") == (1 if worker == "overdue" else 0)


@pytest.mark.parametrize("outcome,body", [
    ("lost", "α\r\nb"), ("reject", "a\r\nb"), ("changed", "α\r\nb"),
    ("lost", "a\rb"), ("reject", "a\nb"),
])
def test_issue_body_survives_pickup_readback(pickup, outcome, body):
    repo, env = pickup
    # The editor could not start and the first readback also failed.
    edit = "reject_unreadable" if outcome == "reject" else "interrupt"
    env.update(LOOP_TEST_STAGE="implement", PICKUP=edit, ISSUE_BODY=body)
    (repo / "label").write_text("ai:available")
    run_tick(repo, env, False)
    first, = launches(repo)
    root = repo / ".claude/worktrees"
    request = root / ".tick-state/pickup-issue-7.json"
    if outcome == "changed":
        env["ISSUE_BODY"] += "!"
    if outcome != "reject":
        (repo / "label").write_text("ai:implementing")
    env["PICKUP"] = "success"
    run_tick(repo, env, False)
    assert request.exists() == (outcome == "changed")
    assert group_gone(first["pgid"]) == (outcome == "reject")
    assert len(launches(repo)) == (2 if outcome == "reject" else 1)
    action = {"reject": "pickup_rejected", "lost": "pickup_confirmed", "changed": "pickup_pending"}
    assert any(e["action"] == action[outcome] for e in tick_entries(repo))


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("loop", [False, True])
@pytest.mark.parametrize("outcome", ["success", "lost", "unreadable", "reject"])
def test_pickup_across_restart(pickup, stage, loop, outcome):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    root = repo / ".claude/worktrees"
    path = root / f"{kind}-7/dispatch.json"
    (repo / "label").write_text(pre)
    env.update(LOOP_TEST_STAGE=stage, PICKUP=outcome)
    run_tick(repo, env, loop)
    assert len(launches(repo)) == 1
    assert (repo / "label").read_text() == (busy if outcome in ("success", "lost") else pre)
    if outcome == "reject":
        check_refusals(repo, stage, 1)
        assert not path.exists()
        archived, = (root / ".harvest-evidence").glob(f"{kind}-7-*/scratch")
        assert (archived / "recovery.txt").read_text() == stage
        assert group_gone(launches(repo)[0]["pgid"])
        for _ in range(4):
            run_tick(repo, env, loop)
        assert len(launches(repo)) == 3
        check_refusals(repo, stage, 3)
        assert all(group_gone(call["pgid"]) for call in launches(repo))
        assert (repo / "label").read_text() == pre
        assert any(e["action"] == "pickup_exhausted" for e in tick_entries(repo))
        assert "stop=false" in cadence_lines(repo / "tick.stderr")[-1]
        return

    assert edits(repo, kind) == [(pre, busy)]
    marker = json.loads(path.read_text())
    first, = launches(repo)
    assert marker["pid"] == marker["pgid"] == os.getpgid(first["pid"])
    assert marker["stage"] == stage and marker["pre_label"] == pre
    run_tick(repo, env, loop)
    assert launches(repo) == [first]
    assert edits(repo, kind) == [(pre, busy)]
    assert json.loads(path.read_text()) == marker and exists_pid(first["pid"])
    if outcome == "unreadable":
        assert any(e["action"] == "pickup_pending" for e in tick_entries(repo))
        # The edit was applied. A fresh read can now see it.
        (repo / "label").write_text(busy)
        env["PICKUP"] = "success"
        run_tick(repo, env, loop)
        assert launches(repo) == [first] and exists_pid(first["pid"])
        assert json.loads(path.read_text()) == marker
    else:
        assert sum(e["action"] == "launch" for e in tick_entries(repo)) == 1
    assert not (root / f".tick-state/pickup-{kind}-7.json").exists()
    assert any(e["action"] == "pickup_confirmed" for e in tick_entries(repo)) == (outcome != "success")


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("blocked", [True, False])
def test_surviving_pickup_edit(pickup, stage, blocked):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="interrupt", DELAY_EDIT="1")
    label = repo / "label"
    label.write_text(pre)
    root = repo / ".claude/worktrees"
    marker = root / f"{kind}-7/dispatch.json"
    request = root / f".tick-state/pickup-{kind}-7.json"
    run_tick(repo, env, False)
    first, = launches(repo)
    saved = marker.read_bytes(), request.read_bytes()
    env["PICKUP"] = "success"
    try:
        if blocked:
            run_tick(repo, env, loop=stage == "fix")
            assert launches(repo) == [first] and exists_pid(first["pid"])
            assert label.read_text() == pre
            assert (marker.read_bytes(), request.read_bytes()) == saved
            assert not list(root.glob("*-attempts"))
            assert not list((root / ".harvest-evidence").glob("*/scratch"))
            assert any(e["action"] == "pickup_pending" for e in tick_entries(repo))
    finally:
        (repo / "release-edit").touch()
        if sys.platform == "linux":
            _, status = os.waitpid(int((repo / "editor").read_text()), 0)
            assert os.waitstatus_to_exitcode(status) == 0
    deadline = time.monotonic() + 10
    while label.read_text() != busy:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    run_tick(repo, env, False)
    assert any(e["action"] == "pickup_confirmed" for e in tick_entries(repo))
    assert marker.read_bytes() == saved[0] and not request.exists()
    assert launches(repo) == [first] and exists_pid(first["pid"])
    assert edits(repo, kind) == [(pre, busy)] and label.read_text() == busy


@pytest.mark.parametrize("stage", STAGES)
def test_transmitted_pickup_survives_editor_exit(pickup, stage):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="delayed")
    label = repo / "label"
    label.write_text(pre)
    root = repo / ".claude/worktrees"
    marker = root / f"{kind}-7/dispatch.json"
    request = root / f".tick-state/pickup-{kind}-7.json"
    run_tick(repo, env, False)
    first, = launches(repo)
    # The service has the request. The client already exited and both
    # the initial read and a fresh controller still see the old label.
    assert (repo / "transmitted").read_text() == busy
    assert label.read_text() == pre and exists_pid(first["pid"])
    assert json.loads(request.read_text())["edit_started"] is True
    saved = marker.read_bytes(), request.read_bytes()
    run_tick(repo, env, False)
    assert (marker.read_bytes(), request.read_bytes()) == saved
    assert label.read_text() == pre and exists_pid(first["pid"])
    assert not list(root.glob("*-attempts"))
    assert not list((root / ".harvest-evidence").glob("*/scratch"))
    (repo / "transmitted").replace(label)
    run_tick(repo, env, False)
    assert edits(repo, kind) == [(pre, busy)] and label.read_text() == busy
    assert launches(repo) == [first] and exists_pid(first["pid"])
    assert marker.exists() and not request.exists()
    assert any(e["action"] == "pickup_confirmed" for e in tick_entries(repo))


@pytest.mark.parametrize("code", [1, 255, 0, -9, 256, True, 1.0, "1", None])
def test_pickup_edit_exit_validation(tmp_path, code):
    path = tmp_path / "pickup-pr-7.json"
    pending = {"stage": "review", "binding": "a" * 64, "issue_digest": "b" * 64, "attempt": 0}
    path.write_text(json.dumps({**pending, "edit_exit": code}))
    if type(code) is int and code in (1, 255):
        assert tick._pickup_record(path, "pr")["edit_exit"] == code
    else:
        with pytest.raises(ValueError):
            tick._pickup_record(path, "pr")


@pytest.mark.parametrize("fields", [
    {"edit_not_started": True}, {"edit_not_started": False}, {"edit_not_started": 1},
    {"edit_not_started": "true"}, {"edit_not_started": True, "edit_exit": 1},
    {"edit_started": True}, {"edit_started": 1}, {"edit_started": False},
    {"edit_started": True, "edit_not_started": True}, {"edit_started": True, "edit_exit": 1},
])
def test_pickup_rejection_evidence(tmp_path, fields):
    path = tmp_path / "pickup-pr-7.json"
    pending = {"stage": "review", "binding": "a" * 64, "issue_digest": "b" * 64, "attempt": 0}
    path.write_text(json.dumps({**pending, **fields}))
    if len(fields) == 1 and next(iter(fields.values())) is True:
        assert tick._pickup_record(path, "pr") == {**pending, **fields}
    else:
        with pytest.raises(ValueError):
            tick._pickup_record(path, "pr")


def test_confirmed_edit_cannot_release_another_pickup(pickup):
    repo, env = pickup
    env.update(LOOP_TEST_STAGE="review", PICKUP="success")
    (repo / "label").write_text("ai:revised")
    pending = repo / ".claude/worktrees/.tick-state/pickup-pr-7.json"
    inject_controller(repo, env, """
        import subprocess
        communicate = subprocess.Popen.communicate
        def replace_pickup(editor, *args, **kwargs):
            result = communicate(editor, *args, **kwargs)
            if editor.args[0] == "gh" and editor.args[2:3] == ["edit"]:
                path = Path(".claude/worktrees/.tick-state/pickup-pr-7.json")
                record = json.loads(path.read_text())
                path.write_text(json.dumps({**record, "binding": "a" * 64}))
            return result
        subprocess.Popen.communicate = replace_pickup
    """)
    run_tick(repo, env, False)
    first, = launches(repo)
    env.pop("PYTHONPATH")
    run_tick(repo, env, False)
    assert pending.exists() and json.loads(pending.read_text())["binding"] == "a" * 64
    assert any(e["action"] == "pickup_pending" and "ownership changed" in e["reason"]
               for e in tick_entries(repo))
    assert launches(repo) == [first] and exists_pid(first["pid"])
    assert edits(repo, "pr") == [("ai:revised", "ai:reviewing")]
    assert (repo / "label").read_text() == "ai:reviewing"


@pytest.mark.parametrize("fault", ["signal", "write_error", "changed_record", "wait_error"])
def test_missing_rejection_cannot_authorize_rollback(pickup, fault):
    repo, env = pickup
    env.update(LOOP_TEST_STAGE="review", PICKUP=fault)
    (repo / "label").write_text("ai:revised")
    root = repo / ".claude/worktrees"
    request = root / ".tick-state/pickup-pr-7.json"
    if fault == "write_error":
        inject_controller(repo, env, """
            replace = os.replace
            def refuse_update(src, dest):
                if (Path(dest).name == "pickup-pr-7.json" and Path(dest).exists()
                        and "edit_not_started" in json.loads(Path(src).read_text())):
                    raise OSError("disk full")
                return replace(src, dest)
            os.replace = refuse_update
        """)
    elif fault == "wait_error":
        inject_controller(repo, env, """
            import subprocess
            communicate = subprocess.Popen.communicate
            def fail_wait(editor, *args, **kwargs):
                result = communicate(editor, *args, **kwargs)
                if editor.args[0] == "gh" and editor.args[2:3] == ["edit"]:
                    Path("wait-failed").touch()
                    raise PermissionError("could not collect edit result")
                return result
            subprocess.Popen.communicate = fail_wait
        """)
    run_tick(repo, env, False)
    first, = launches(repo)
    env.pop("PYTHONPATH", None)
    env["PICKUP"] = "success"
    run_tick(repo, env, False)
    assert launches(repo) == [first] and exists_pid(first["pid"])
    if fault in ("signal", "wait_error"):
        assert edits(repo, "pr") == [("ai:revised", "ai:reviewing")]
        assert json.loads(request.read_text())["edit_started"] is True
        if fault == "wait_error":
            assert (repo / "wait-failed").is_file()
    else:
        check_refusals(repo, "review", 1)
    assert (repo / "label").read_text() == "ai:revised"
    assert (root / "pr-7/dispatch.json").exists() and not (root / "7-attempts").exists()
    if fault == "changed_record":
        assert request.read_text() == "{}"
    else:
        assert json.loads(request.read_text())["attempt"] == 0


@pytest.mark.parametrize("change", [
    "applied", "head", "hold", "stage", "actor", "marker", "identity", "damaged", "unchanged",
    "legacy_exit", "legacy_success",
])
def test_interrupted_pickup_preserves_ownership(pickup, change):
    repo, env = pickup
    env.update(LOOP_TEST_STAGE="review", PICKUP="interrupt")
    label = repo / "label"
    label.write_text("ai:revised")
    path = repo / ".claude/worktrees/pr-7/dispatch.json"
    run_tick(repo, env, False)
    first, = launches(repo)
    marker = json.loads(path.read_text())
    assert marker["pgid"] == os.getpgid(first["pid"])
    if change.startswith("legacy"):
        request = path.parent.parent / ".tick-state/pickup-pr-7.json"
        saved = json.loads(request.read_text())
        saved.pop("edit_started", None)
        request.write_text(json.dumps({**saved, "edit_exit": 1}))
        if change == "legacy_success":
            label.write_text("ai:reviewing")
    elif change == "head":
        (repo / "published-head").write_text("c" * 40)
    elif change == "hold":
        label.write_text("ai:revised\nai:needs-human-decision")
    elif change == "stage":
        label.write_text("ai:changes-requested")
    elif change == "actor":
        (repo / "label-events.json").write_text(json.dumps([{
            "__typename": "LabeledEvent", "id": "new", "createdAt": "2026-12-07T10:00:00Z",
            "actor": {"__typename": "User", "login": "someone-else"}, "label": {"name": "ai:revised"},
        }]))
    elif change == "applied":
        label.write_text("ai:reviewing")
    elif change == "marker":
        marker["dispatch_id"] = "replacement"
        path.write_text(json.dumps(marker))
    elif change == "damaged":
        request = path.parent.parent / ".tick-state/pickup-pr-7.json"
        record = json.loads(request.read_text())
        record["issue_digest"] = False
        request.write_text(json.dumps(record))
    elif change == "identity":
        marker["start_time"] -= 500
        path.write_text(json.dumps(marker))
    expected = label.read_text()
    env["PICKUP"] = "reject"
    run_tick(repo, env, False)
    assert edits(repo, "pr") == [("ai:revised", "ai:reviewing")]
    assert label.read_text() == expected
    assert launches(repo) == [first] and exists_pid(first["pid"])
    assert json.loads(path.read_text()) == marker
    action = "pickup_confirmed" if change in ("applied", "legacy_success") else "pickup_pending"
    assert any(e["action"] == action for e in tick_entries(repo))


@pytest.mark.parametrize("history,current,actor,allowed", [
    (["ai:blocked", "ai:reviewing"], ["ai:reviewing", "ai:other"], "owner", True),
    (["ai:reviewing"], ["ai:reviewing"], "owner", True),
    (["ai:blocked", "ai:reviewing"], ["ai:reviewing"], "other", False),
    (["ai:reviewing"], ["ai:reviewing", "ai:needs-human-decision"], "owner", False),
    (["ai:reviewing", "ai:planned"], ["ai:reviewing"], "owner", False),
    (["ai:reviewing"], ["ai:fixing"], "owner", False),
    (["ai:reviewing", "ai:revised"], ["ai:reviewing", "ai:revised"], "owner", False),
    (["ai:reviewing"], [None, "ai:reviewing"], "owner", False),
])
def test_pickup_readback_checks_workflow_and_actor(monkeypatch, history, current, actor, allowed):
    marker = dict(stage="review", pr_number=7, base_ref="main", head_sha="a" * 40, pre_label="ai:revised")
    snapshot = dict(number=7, state="OPEN", baseRefName="main", headRefOid=marker["head_sha"],
                    author={"login": "owner"}, isCrossRepository=False,
                    headRepository={"nameWithOwner": "example/loop"}, labels=[{"name": s} for s in current])
    events = [{"__typename": "LabeledEvent", "createdAt": "2026-12-07T10:00:00Z",
               "actor": {"__typename": "User", "login": login}, "label": {"name": label}}
              for label, login in [("ai:blocked", "owner"), ("ai:reviewing", actor)]]
    monkeypatch.setattr(tick, "TRUSTED_REVIEW_AUTHOR", "owner")
    monkeypatch.setattr(tick, "TRUSTED_HEAD_REPO", "example/loop")
    monkeypatch.setattr(tick, "_read_pr_pickup", lambda n: ("OPEN", history, events))
    monkeypatch.setattr(tick, "gh_json", lambda *args: snapshot)
    if allowed:
        assert tick._pickup_readback(marker, {"attempt": 0, "edit_started": True}) == "ai:reviewing"
        with pytest.raises(ValueError):
            tick._pickup_readback(marker, {"attempt": 0})
    else:
        with pytest.raises(ValueError):
            tick._pickup_readback(marker, {"attempt": 0, "edit_started": True})


@pytest.mark.parametrize("stage,outcome", [
    ("implement", "lost"), ("review", "lost"), ("fix", "lost"),
    ("implement", "reject"), ("review", "reject"),
])
def test_pickup_ignores_nonworkflow_labels(pickup, stage, outcome):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP=outcome, EXTRA_LABEL="ai:blocked")
    label = repo / "label"
    label.write_text(pre)
    root = repo / ".claude/worktrees"
    request = root / f".tick-state/pickup-{kind}-7.json"
    work = root / f"{kind}-7"
    if outcome == "lost":
        (repo / "block-history").touch()
    run_tick(repo, env, False)
    first, = launches(repo)
    if outcome == "reject":
        check_refusals(repo, stage, 1)
        assert group_gone(first["pgid"]) and not work.exists()
        counter, = root.glob("*-attempts")
        assert counter.read_text() == "1" and label.read_text() == pre
        env["PICKUP"] = "success"
        del env["PYTHONPATH"]
        run_tick(repo, env, False)
        assert len(launches(repo)) == 2 and edits(repo, kind) == [(pre, busy)]
    else:
        assert request.exists() and label.read_text() == busy
        (repo / "block-history").unlink()
        run_tick(repo, env, False)
        assert launches(repo) == [first] and exists_pid(first["pid"])
        assert edits(repo, kind) == [(pre, busy)] and label.read_text() == busy
        assert any(e["action"] == "pickup_confirmed" for e in tick_entries(repo))
        assert not list(root.glob("*-attempts"))
    assert not request.exists()


@pytest.mark.parametrize("stage,worker", [
    ("review", "no_result"), ("review", "finished"), ("implement", "finished"),
    ("fix", "finished"), ("fix", "overdue"),
    *((stage, fault) for stage in STAGES for fault in ("unnamed_error", "unsaved_refusal")),
])
def test_unstarted_edit_cannot_claim_competing_pickup(pickup, stage, worker):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="reject_unreadable")
    label = repo / "label"
    label.write_text(pre)
    if worker == "unnamed_error":
        env["FAIL_EXEC"] = "1"
    if worker == "unsaved_refusal":
        inject_controller(repo, env, """
            replace = os.replace
            def refuse_update(src, dest):
                if Path(dest).name.startswith("pickup-") and "edit_not_started" in json.loads(Path(src).read_text()):
                    Path("write-denied").touch()
                    raise OSError("disk full")
                return replace(src, dest)
            os.replace = refuse_update
        """)
    run_tick(repo, env, False)
    first, = launches(repo)
    root = repo / ".claude/worktrees"
    work = root / f"{kind}-7"
    request = root / f".tick-state/pickup-{kind}-7.json"
    pending = json.loads(request.read_text())
    assert pending["attempt"] == 0
    if worker == "unsaved_refusal":
        assert (repo / "write-denied").exists() and "edit_not_started" not in pending
    elif worker != "unnamed_error":
        assert pending["edit_not_started"] is True
    marker = (work / "dispatch.json").read_bytes()

    # A different pickup uses the same login before we can pin a rollback.
    label.write_text(busy)
    env["PICKUP"] = "success"
    del env["PYTHONPATH"]
    if worker == "overdue":
        inject_controller(repo, env, """
            now = time.time
            time.time = lambda: now() + 86400
        """)
    else:
        finish_worker(repo, first, work, stage, no_result=worker != "finished")
    run_tick(repo, env, False)
    check_refusals(repo, stage, 1)
    assert launches(repo) == [first] and group_gone(first["pgid"])
    assert label.read_text() == busy and not (repo / "posted-comment.md").exists()
    assert json.loads(request.read_text()) == pending and (work / "dispatch.json").read_bytes() == marker
    assert not list(root.glob("*-attempts")) and not (root / ".harvest-evidence").exists()
    actions = [e["action"] for e in tick_entries(repo)]
    assert "pickup_confirmed" not in actions and "harvest" not in actions
    assert ("pickup_timeout" in actions) == (worker == "overdue")
    if worker == "unnamed_error":
        assert pending["edit_not_started"] is True


@pytest.mark.parametrize("stage", STAGES)
def test_orphan_after_rejection_keeps_marker(pickup, stage):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="orphan")
    (repo / "label").write_text(pre)
    path = repo / f".claude/worktrees/{kind}-7/dispatch.json"
    run_tick(repo, env, False)
    first, = launches(repo)
    marker = json.loads(path.read_text())
    assert group_gone(marker["pgid"]) is False
    assert not exists_pid(marker["pid"])
    run_tick(repo, env, False)
    check_refusals(repo, stage, 1)
    assert (repo / "label").read_text() == pre
    assert json.loads(path.read_text()) == marker
    assert launches(repo) == [first] and os.getpgid(first["pid"]) == marker["pgid"]
    # Its stdout reader died with the wrapper. Stop the orphan before
    # fixture teardown asks writers to print their final result.
    os.kill(first["pid"], signal.SIGTERM)


def test_rejected_pickup_survives_failed_archive(pickup):
    repo, env = pickup
    env.update(LOOP_TEST_STAGE="review", PICKUP="reject_unreadable")
    (repo / "label").write_text("ai:revised")
    root = repo / ".claude/worktrees"
    path = root / "pr-7/dispatch.json"
    run_tick(repo, env, False)
    first, = launches(repo)
    marker = json.loads(path.read_text())
    env["PICKUP"] = "reject"
    archive = root / ".harvest-evidence"
    archive.touch()
    run_tick(repo, env, False)
    assert group_gone(marker["pgid"])
    assert json.loads(path.read_text()) == marker
    assert launches(repo) == [first]
    assert (root / "7-attempts").read_text() == "1"
    # A new owner takes the same busy label while archive repair is pending.
    # This cannot confirm pickup of the group we already stopped.
    (repo / "label").write_text("ai:reviewing")
    run_tick(repo, env, False)
    check_refusals(repo, "review", 1)
    assert (repo / "label").read_text() == "ai:reviewing"
    assert json.loads(path.read_text()) == marker
    (repo / "label").write_text("ai:revised")
    archive.unlink()
    run_tick(repo, env, False)
    assert len(launches(repo)) == 2 and not path.exists()
    assert (root / "7-attempts").read_text() == "2"
    assert (archive / f"pr-7-{marker['dispatch_id']}/scratch/recovery.txt").read_text() == "review"


@pytest.mark.parametrize("stage,change", [
    ("review", "crash"), ("implement", "unlink"), ("fix", "unlink"),
    ("review", "counter"), ("implement", "marker"), ("fix", "owner"), ("fix", "pin"),
    ("review", "incomplete"),
])
def test_restart_after_pickup_archive_move(pickup, stage, change):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="reject", FAILURE=change)
    (repo / "label").write_text(pre)
    root = repo / ".claude/worktrees"
    request = root / f".tick-state/pickup-{kind}-7.json"
    counter = root / ("issue-7-attempts" if kind == "issue" else "7-attempts")
    inject_controller(repo, env, """
        rename = os.rename
        def move(src, dest):
            rename(src, dest)
            if Path(dest).name == "scratch" and os.environ["FAILURE"] == "crash":
                os._exit(71)
        os.rename = move
        def fail_retirement(event, args):
            if event == "os.remove" and Path(args[0]).name.startswith("pickup-"):
                raise PermissionError("cannot retire pickup")
        sys.addaudithook(fail_retirement)
    """)
    run_tick(repo, env, False, expected_exit=71 if change == "crash" else 0)
    first, = launches(repo)
    assert group_gone(first["pgid"]) and not (root / f"{kind}-7").exists()
    archive, = (root / ".harvest-evidence").glob(f"{kind}-7-*/scratch")
    assert (archive / "recovery.txt").read_text() == stage
    assert request.exists() and counter.read_text() == "1"
    del env["PYTHONPATH"]
    if change == "counter":
        counter.unlink()
    elif change == "marker":
        (archive / "dispatch.json").write_text("{}")
    elif change == "owner":
        (repo / "label").write_text(busy)
    elif change == "pin":
        (root / ".tick-state/publication/fix-7.json").write_text("{}")
    elif change == "incomplete":
        (archive.parent / ".prepared").unlink()
    run_tick(repo, env, False)
    if change not in ("crash", "unlink"):
        assert request.exists() and launches(repo) == [first]
        check_refusals(repo, stage, 1)
        assert (repo / "label").read_text() == (busy if change == "owner" else pre)
    else:
        assert not request.exists()
        assert len(launches(repo)) == 2 and counter.read_text() == "2"
        check_refusals(repo, stage, 2)
        assert (archive / "recovery.txt").read_text() == stage


@pytest.mark.parametrize("stage,only", [
    ("implement", False), ("review", False), ("implement", True), ("fix", True),
])
def test_rejected_pickup_loop_reaches_quiet_stop(pickup, stage, only):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="reject")
    (repo / "label").write_text(pre)
    args = ["--only", "#7" if kind == "issue" else "pr:7"] if only else []
    lines = run_pickup_loop(repo, env, args)
    assert "heartbeat 1/2" in lines[-2] and "stop=false" in lines[-2]
    assert "heartbeat 2/2" in lines[-1] and "stop=true" in lines[-1]
    stop = "loop_only_stop" if only else "loop_quiescent_stop"
    assert any(e["action"] == stop for e in tick_entries(repo))
    assert any(e["action"] == "pickup_exhausted" for e in tick_entries(repo))
    assert len(launches(repo)) == 3
    check_refusals(repo, stage, 3)
    assert all(group_gone(call["pgid"]) for call in launches(repo))
    assert (repo / "label").read_text() == pre


def test_unrecorded_starts_reach_quiet_stop(pickup):
    repo, env = pickup
    env.update(LOOP_TEST_STAGE="implement", PICKUP="success", DENY="request")
    (repo / "label").write_text("ai:available")
    lines = run_pickup_loop(repo, env, [], setup=DENY_RECORD)
    assert "heartbeat 2/2" in lines[-1] and "stop=true" in lines[-1]
    assert len(launches(repo)) == 3 and not edits(repo, "issue")
    assert all(group_gone(call["pgid"]) for call in launches(repo))


@pytest.mark.parametrize("probe", ["queue", "hold"])
def test_direct_cadence_stays_warm_on_read_start_failure(monkeypatch, probe):
    def unavailable(*args):
        raise BlockingIOError(11, "temporarily unavailable")

    monkeypatch.setattr(tick, "read_authoritative_in_flight_labels", lambda: [])
    monkeypatch.setattr(tick, "_scan_marker_identities", lambda: [])
    monkeypatch.setattr(tick, "_nearest_actionable_engine_deadline", lambda: None)
    if probe == "hold":
        monkeypatch.setattr(tick, "read_authoritative_human_holds", unavailable)
        monkeypatch.setattr(tick, "_queue_page_has_dispatchable", lambda *args: False)
    else:
        monkeypatch.setattr(tick, "_queue_page_has_dispatchable", unavailable)
    state = tick._observe_loop_state()
    assert state["actionable_queue"] and not state["quiescent"]


@pytest.mark.parametrize("stage,args,read,occurrence", [
    ("review", [], "pr view 7 --json labels", 1),
    ("review", [], "pr list --state open --label ai:implemented", 1),
    ("implement", ["#7"], "issue view 7 --json closedByPullRequestsReferences", 2),
    ("implement", ["--only", "#7"], "issue view 7 --json closedByPullRequestsReferences", 1),
    ("fix", ["--only", "pr:7"], "pr view 7 --json labels,state", 1),
    ("review", ["pr:7"], "pr view 7 --json labels,state", 1),
    ("review", [], "pr list --label ai:implemented", 1),
    ("fix", ["--only", "pr:7"], "pr view 7 --json number,state,labels", 1),
])
def test_pickup_loop_recovers_after_observation_start_failure(pickup, stage, args, read, occurrence):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="lost")
    (repo / "label").write_text(pre)
    (repo / "block-history").touch()
    run_tick(repo, env, False)
    first, = launches(repo)
    root = repo / ".claude/worktrees"
    request = root / f".tick-state/pickup-{kind}-7.json"
    assert request.exists() and (repo / "label").read_text() == busy

    env.update(FAIL_READ=read, OCCURRENCE=str(occurrence), WORKER_GROUP=str(first["pgid"]))
    lines = run_pickup_loop(repo, env, args, setup="""
        remaining = int(os.environ["OCCURRENCE"])
        def fail_read(event, args):
            global remaining
            if event != "subprocess.Popen" or args[0] != "gh":
                return
            read = os.environ["FAIL_READ"].split()
            if args[1][1:1+len(read)] == read:
                remaining -= 1
                if remaining == 0:
                    os.killpg(int(os.environ["WORKER_GROUP"]), 0)
                    Path("failed-read").touch()
                    raise BlockingIOError(11, "temporarily unavailable")
        sys.addaudithook(fail_read)
    """)
    assert (repo / "failed-read").exists()
    assert "stop=false" in lines[0] and "stop=true" in lines[-1]
    assert launches(repo) == [first] and group_gone(first["pgid"])
    terminal = "ai:ready-for-human" if stage == "review" else "ai:needs-human-decision"
    assert edits(repo, kind) == [(pre, busy), (busy, terminal)]
    assert not request.exists() and not list(root.glob("*-attempts"))
    actions = [e["action"] for e in tick_entries(repo)]
    if args[:1] == ["--only"] and "closedBy" in read:
        assert actions.index("only_scope_unreadable") < actions.index("pickup_confirmed")
    assert actions.index("pickup_confirmed") < actions.index("harvest")


@pytest.mark.parametrize("stage,args,settled", [
    ("implement", [], ""),
    ("implement", ["--only", "#7"], ""),
    ("review", ["--only", "pr:7"], ""),
    ("implement", ["--only", "pr:8"], ""),
    ("fix", [], ""),
    ("review", [], "hold"),
    ("implement", ["--only", "#7"], "closed"),
])
def test_finished_pickup_loop_retries_confirmation(pickup, stage, args, settled):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="lost")
    label = repo / "label"
    label.write_text(pre)
    (repo / "block-history").touch()
    run_tick(repo, env, False)
    first, = launches(repo)
    root = repo / ".claude/worktrees"
    request = root / f".tick-state/pickup-{kind}-7.json"
    work = root / f"{kind}-7"
    assert request.exists() and label.read_text() == busy
    finish_worker(repo, first, work, stage)
    if settled == "hold":
        label.write_text(busy + "\nai:needs-human-decision")
    elif settled == "closed":
        (repo / "pr-state").write_text("CLOSED")
    if "pr:8" in args:
        (repo / "target-items.json").write_text(json.dumps({
            "pr:8": {"number": 8, "state": "CLOSED", "labels": []},
        }))
    lines = run_pickup_loop(repo, env, args)
    assert launches(repo) == [first]
    assert "stop=true" in lines[-1]
    if settled:
        assert len(lines) == (1 if args else 2)
        assert edits(repo, kind) == [(pre, busy)] and request.exists()
        return
    assert all("stop=false" in line and "heartbeat" not in line for line in lines[:2]), lines
    terminal = "ai:ready-for-human" if stage == "review" else "ai:needs-human-decision"
    assert edits(repo, kind) == [(pre, busy), (busy, terminal)]
    assert not request.exists() and not (work / "dispatch.json").exists()
    actions = [e["action"] for e in tick_entries(repo)]
    assert actions.count("pickup_pending") >= 3
    assert actions.index("pickup_confirmed") < actions.index("harvest")


@pytest.mark.parametrize("stage", ["review", "implement"])
def test_uncertain_exhaustion_stays_warm(pickup, stage):
    repo, env = pickup
    kind, pre, busy = STAGES[stage]
    env.update(LOOP_TEST_STAGE=stage, PICKUP="reject")
    (repo / "label").write_text(pre)
    root = repo / ".claude/worktrees"
    counter = root / ("issue-7-attempts" if kind == "issue" else "7-attempts")
    counter.write_text("2")
    run_tick(repo, env, False)
    assert counter.read_text() == "3" and group_gone(launches(repo)[0]["pgid"])
    if kind == "issue":
        env["ISSUE_BODY"] = "New requirements"
        args = ["--only", "#7"]
    else:
        (repo / "published-head").write_text("c" * 40)
        args = []
    result = subprocess.run(
        ["bash", str(Path(__file__).parents[1] / "tick.sh"), *args],
        cwd=repo, env=env, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stderr
    assert "pickup_pending" in result.stderr and "stop=false" in result.stderr
    assert "quiescent (heartbeat" not in result.stderr
    assert len(launches(repo)) == 1
    check_refusals(repo, stage, 1)


@pytest.mark.parametrize("watcher", [False, True])
def test_rollback_reaps_sole_child(tmp_path, monkeypatch, watcher):
    monkeypatch.setattr(tick, "WT_ROOT", str(tmp_path))
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            start_new_session=True)
    tick._track_engine_child(proc)
    monkeypatch.setattr(tick.process_control, "pgid_is_alive",
                        lambda group: group == proc.pid and pgid_is_alive(group))
    stop = threading.Event()
    thread = tick._start_wake_watcher(stop, threading.Event()) if watcher else None
    try:
        assert tick._terminate_engine(proc, 7, "review", "codex")
        assert proc.returncode == -signal.SIGTERM
        assert not pgid_is_alive(proc.pid)
    finally:
        stop.set()
        if thread:
            thread.join(timeout=10)
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


def test_group_probe_error_is_not_death(monkeypatch):
    def unavailable(*args):
        raise OSError("group probe unavailable")

    monkeypatch.setattr(os, "killpg", unavailable)
    assert pgid_is_alive(os.getpgrp())


def test_signal_lookup_failure_still_checks_group():
    def lost_leader(group, sig):
        raise ProcessLookupError

    assert not process_control.terminate_process_group(
        42, grace_seconds=0, kill_grace_seconds=0, poll_interval=0.1,
        group_is_alive=lambda _: True, send_group_signal=lost_leader,
    )


# --- Helpers ---


def attempt_counter(root, kind):
    return root / ("issue-7-attempts" if kind == "issue" else "7-attempts")


def finish_worker(repo, first, work, stage, *, no_result=False):
    if no_result:
        os.killpg(first["pgid"], signal.SIGKILL)
    else:
        (repo / "engine-exit").touch()
    deadline = time.monotonic() + 15
    while not group_gone(first["pgid"]):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    result = work / ("review.json" if stage == "review" else "result.json")
    if no_result:
        assert not result.exists() or result.stat().st_size == 0
    else:
        assert result.stat().st_size > 0


def check_refusals(repo, stage, count):
    kind, pre, busy = STAGES[stage]
    assert edits(repo, kind) == []
    expected = ["gh", kind, "edit", "7", "--add-label", busy, "--remove-label", pre,
                "--repo", "github.com/example/loop"]
    assert [json.loads(line) for line in (repo / "refused").read_text().splitlines()] == [expected] * count


def run_pickup_loop(repo, env, args, *, setup=""):
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write("loop_quiescent_stop_after=2\n")
    # Expire only scheduled waits. Keep the loop, watcher, process waits
    # and heartbeat accounting real. Bound the broken loop as well.
    inject_controller(repo, env, setup + """
        import threading
        wait = threading.Event.wait
        ticks = 0
        def expire(self, timeout=None):
            global ticks
            if sys._getframe(1).f_code.co_name == "_wait_next_tick":
                ticks += 1
                assert ticks < 5, "loop did not stop"
                if ticks == 1 and Path("failed-read").exists():
                    Path("engine-exit").touch()
                    deadline = time.monotonic() + 15
                    while True:
                        try:
                            os.killpg(int(os.environ["WORKER_GROUP"]), 0)
                        except ProcessLookupError:
                            break
                        assert time.monotonic() < deadline
                        time.sleep(0.02)
                    Path("block-history").unlink()
                elif ticks == 2:
                    Path("block-history").unlink(missing_ok=True)
                return False
            return wait(self, timeout)
        threading.Event.wait = expire
    """)
    stderr = repo / "tick.stderr"
    with stderr.open("w") as stream:
        proc = subprocess.Popen(
            ["bash", str(Path(__file__).parents[1] / "tick.sh"), "--loop", *args],
            cwd=repo, env=env, stdout=stream, stderr=stream,
        )
        try:
            wait_for(lambda: reap_and_check(repo, lambda: proc.poll() is not None),
                     proc, stderr, timeout=120)
            assert proc.returncode == 0, stderr.read_text()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    return cadence_lines(stderr)


def inject_controller(repo, env, code):
    """Inject a boundary failure into the tick process only."""
    env["PYTHONPATH"] = str(repo.parent)
    setup = REFUSE_EDITOR if env["PICKUP"] in REFUSALS else ""
    (repo.parent / "sitecustomize.py").write_text(
        'import json, os, sys, time\nfrom pathlib import Path\nif Path(sys.argv[0]).name == "tick.py":\n'
        + textwrap.indent(setup + textwrap.dedent(code), "    ")
    )


def reap_and_check(repo, finished):
    # On Linux smoke_repo adopts orphaned grandchildren. Simulate init
    # collecting them, without reaping the controller's child.
    # A peer can still be writing its argv. Assertions read the complete log.
    for call in launches(repo, errors=[]):
        group_gone(call["pgid"])
    return finished()


def run_tick(repo, env, loop, *, expected_exit=0, args=None):
    """Stop the controller after its decision, leaving the engine to the next tick."""
    if env["PICKUP"] in REFUSALS and "PYTHONPATH" not in env:
        inject_controller(repo, env, "")
    if args is None:
        args = ["#7" if env["LOOP_TEST_STAGE"] == "implement" else "pr:7"]
    command = ["bash", str(Path(__file__).parents[1] / "tick.sh")]
    if loop:
        command.append("--loop")
    stderr = repo / "tick.stderr"
    with stderr.open("w") as stream:
        proc = subprocess.Popen([*command, *args], cwd=repo, env=env, stdout=stream, stderr=stream)
        try:
            if env["PICKUP"] == "interrupt":
                assert proc.wait(timeout=60) == -signal.SIGKILL, stderr.read_text()
                if sys.platform == "linux" and not env.get("DELAY_EDIT"):
                    os.waitpid(int((repo / "editor").read_text()), 0)
                return
            def finished():
                return proc.poll() is not None or cadence_lines(stderr)

            wait_for(lambda: reap_and_check(repo, finished), proc, stderr, timeout=90)
            if loop and proc.poll() is None:
                proc.terminate()
            assert proc.wait(timeout=15) == expected_exit, stderr.read_text()
            if not expected_exit:
                assert cadence_lines(stderr), stderr.read_text()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


# Deny one controller record only after the worker has really started.
DENY_RECORD = """
        replace = os.replace
        def deny_record(src, dest):
            name, field = {"request": ("pickup-", "attempt"), "marker": ("dispatch.json", "pid")}[os.environ["DENY"]]
            # The evidence copy under the archive is a different file.
            live = Path(dest).parent.name in (".tick-state", "pr-7", "issue-7")
            if live and Path(dest).name.startswith(name) and field in json.loads(Path(src).read_text()):
                end = time.monotonic() + 15
                while not Path("engine-started").exists():
                    # The settled marker is written again after its worker stopped.
                    if Path("denied").exists() and name == "dispatch.json" and settling(dest):
                        break
                    assert time.monotonic() < end
                    time.sleep(.02)
                Path("engine-started").unlink(missing_ok=True)
                Path("denied").touch()
                raise PermissionError("cannot persist " + os.environ["DENY"])
            return replace(src, dest)
        def settling(marker):
            work = Path(marker).parent
            guard = work.parent / ".tick-state" / ("pickup-" + work.name + ".json")
            return json.loads(guard.read_text()).get("stopped") is True
        os.replace = deny_record
"""


REFUSALS = ("reject","reject_unreadable", "write_error", "changed_record", "orphan")
REFUSE_EDITOR = '''
import signal, subprocess
outcome = os.environ["PICKUP"]
start = subprocess.Popen.__init__
def refuse_editor(self, argv, *args, **kwargs):
    if argv[0] == "gh" and argv[2:3] == ["edit"]:
        deadline = time.monotonic() + 15
        while not Path("engine-started").exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        Path("engine-started").unlink()
        work = Path(".claude/worktrees", argv[1] + "-7")
        (work / "recovery.txt").write_text(os.environ["LOOP_TEST_STAGE"])
        Path("requested").touch()
        with Path("refused").open("a") as log:
            print(json.dumps(argv), file=log)
        if outcome == "changed_record":
            (work.parent / ".tick-state/pickup-pr-7.json").write_text("{}")
        if outcome == "orphan":
            os.kill(json.loads((work / "dispatch.json").read_text())["pid"], signal.SIGKILL)
        # Real exec failure, isolated to the edit. Readbacks still use the shim.
        if os.environ.get("FAIL_EXEC"):
            raise BlockingIOError(11, "Resource temporarily unavailable")
        kwargs["env"] = dict(os.environ, PATH=str(Path("missing-bin").resolve()))
    start(self, argv, *args, **kwargs)
subprocess.Popen.__init__ = refuse_editor
'''


READ = '''
if "EXTRA_LABEL" in os.environ:
    # The label survives edits. GraphQL and gh view need not agree on order.
    item["labels"].insert(0 if "graphql" in a else len(item["labels"]),
                          {"name": os.environ["EXTRA_LABEL"]})
if (root / "requested").exists() and (root / "block-history").exists():
    if any("LABELED_EVENT" in arg for arg in a):
        sys.exit(1)
if "RESOLUTION" in os.environ and fields == ["closedByPullRequestsReferences"]:
    if os.environ["RESOLUTION"] == "error":
        sys.exit(1)
    ref = {"number": 8}
    if os.environ["RESOLUTION"] == "pr_state":
        ref.update(id="PR8", url="https://github.com/example/loop/pull/8",
                   repository={"owner": {"login": "example"}, "name": "loop"})
    print(json.dumps({"closedByPullRequestsReferences": [ref]}))
    sys.exit(0)
if os.environ.get("RESOLUTION") == "pr_state" and a[:3] == ["pr", "view", "8"]:
    print(json.dumps({"number": 8, "state": "UNKNOWN"}))
    sys.exit(0)
if os.environ.get("CONFLICT") == "list_error" and a[:2] == ["pr", "list"] and "ai:reviewing" in a:
    sys.exit(1)
if "ISSUE_BODY" in os.environ:
    item["body"] = os.environ["ISSUE_BODY"]
if (root / "requested").exists() and os.environ.get("PICKUP") in ("unreadable", "reject_unreadable"):
    if any("LABELED_EVENT" in arg for arg in a) or ("state" in fields and "labels" in fields):
        sys.exit(1)
'''

EDIT = '''
    import signal, time
    if "--add-label" in a and a[4] in ("ai:implementing", "ai:reviewing", "ai:fixing"):
        deadline = time.monotonic() + 15
        while not (root / "engine-started").exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        (root / "engine-started").unlink()
        work = root / ".claude/worktrees" / (kind + "-7")
        (work / "recovery.txt").write_text(os.environ["LOOP_TEST_STAGE"])
        (root / "requested").touch()
        outcome = os.environ["PICKUP"]
        if outcome == "signal":
            os.kill(os.getpid(), signal.SIGKILL)
        if outcome == "interrupt":
            (root / "editor").write_text(str(os.getpid()))
            os.kill(os.getppid(), signal.SIGKILL)
            if os.environ.get("DELAY_EDIT"):
                deadline = time.monotonic() + 120
                while not (root / "release-edit").exists():
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
                outcome = "success"
        if outcome == "lost":
            (root / "label").write_text(a[4])
        if outcome == "delayed":
            (root / "transmitted").write_text(a[4])
            print("connection reset by peer", file=sys.stderr)
        if outcome != "success":
            sys.exit(1)
'''
