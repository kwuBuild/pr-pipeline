"""Read-only Mission Control boundaries and status rules."""
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

import pytest

import monitor

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "skills/tick/pr-pipeline.sh"


@pytest.fixture
def target(tmp_path, monkeypatch):
    repo = tmp_path / "consumer"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "https://github.com/example/consumer.git"], check=True)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PR_PIPELINE_HOME", str(ROOT))
    monkeypatch.setenv("PR_PIPELINE_PYTHON", sys.executable)
    monkeypatch.delenv("PIPELINE_REPO", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    shim = tmp_path / "gh"
    shim.write_text('#!/bin/sh\necho "$*" >> ../calls\nexit 1\n')
    shim.chmod(0o755)
    launcher = tmp_path / "pr-pipeline"
    shutil.copyfile(LAUNCHER, launcher)
    launcher.chmod(0o755)
    return repo


@pytest.fixture
def server(target):
    child = subprocess.Popen(["pr-pipeline", "monitor", "--port", "0"], stdout=subprocess.PIPE,
                             text=True)
    try:
        url = child.stdout.readline().strip()
        assert url.startswith("http://127.0.0.1:")
        yield int(url.rsplit(":", 1)[1])
    finally:
        child.terminate()
        child.wait(timeout=4)


def test_launcher_get_gate(server):
    status, headers, body = request(server)
    assert status == 200 and b"Mission Control" in body
    assert "Access-Control-Allow-Origin" not in headers
    assert request(server, "/api/state", Origin=f"http://127.0.0.1:{server}")[0] == 200
    for headers in [{"Host": "other.example"}, {"Host": "127.0.0.1:1"},
                    {"Origin": "https://other.example"}, {"Origin": "null"},
                    {"Sec-Fetch-Site": "cross-site"}]:
        assert request(server, "/api/state", **headers)[0] == 403
    assert request(server, "/../dispatch.json")[0] == 404
    for method in ("POST", "HEAD", "OPTIONS"):
        assert request(server, method=method)[0] >= 400


def test_two_tabs_share_reads_and_failed_github_is_unknown(server, target):
    state = wait_state(server, lambda s: s.get("sources", {}).get("GitHub", {}).get("error")
                       and s.get("sources", {}).get("Engines", {}).get("at"))
    assert state["items"] is None
    assert state["engines"] == []
    assert state["loop"]["reason"] == "record_missing"
    for _ in range(2):
        assert request(server)[0] == 200
        assert json.loads(request(server, "/api/state")[2])["items"] is None
    assert (target.parent / "calls").read_text().count("issues?state=open") == 1
    assert not (target / ".claude").exists()


def test_hung_command_is_bounded():
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        monitor.command(["bash", "-c", "sleep 20"], timeout=0.1)
    assert time.monotonic() - started < 2


def test_snapshot_health_and_unreadable_counters(target):
    root = target / ".claude/worktrees"
    root.mkdir(parents=True)
    (root / "issue-1-attempts").write_text("1")
    (root / "2-attempts").write_text("bad")
    (root / ".engine-cooldowns").mkdir()
    (root / ".engine-cooldowns/codex.json").write_text('{"domain":"codex","reason":"rate","until":2}')
    state = monitor.observations(root)
    assert state["counters"] == {"issue-1": 1, "pr-2": None}
    assert state["cooldowns"][0]["until"] == 2
    assert state["errors"] == ["2-attempts"]
    with pytest.raises(ValueError):
        monitor.snapshot({"schema_version": 2, "source_health": {"status": "empty"}})


def test_idle_reader_health_and_invalid_records():
    stream = monitor.History("example/consumer")
    now = time.time()
    health = dict(schema_version=1, repo=stream.repo, record_type="reader_health", status="empty",
                  history_complete=False, observed_at=now, last_successful_poll_at=now,
                  oldest_retained_at=None, read_failure=None)
    stream.line(json.dumps(health), stderr=True)
    assert not stream.events and stream.source(now)["status"] == "empty"
    assert stream.source(now + 16)["stale"]
    stream.line(json.dumps(dict(health, status="unreadable",
                                read_failure={"error": "PermissionError"})), stderr=True)
    assert stream.source(now)["error"] == "PermissionError"
    stream.line(json.dumps(health), stderr=True)
    assert stream.source(now)["error"] is None
    for bad in ["{", "{}", '{"schema_version":true}', json.dumps(health)]:
        stream.line(bad)
    assert stream.incomplete and not stream.events


def test_malformed_poll_does_not_break_freshness():
    stream = monitor.History("example/consumer")
    health = dict(schema_version=1, repo=stream.repo, record_type="reader_health", status="unreadable",
                  history_complete=False, observed_at=10, last_successful_poll_at="yesterday",
                  read_failure={"error": "PermissionError"})
    stream.line(json.dumps(health), stderr=True)
    assert stream.source(10)["error"] == "Invalid reader health"


def test_malformed_poll_cannot_invent_task_attention():
    stream = monitor.History("example/consumer")
    item = dict(schema_version=1, repo=stream.repo, event="attention", id="a", ts=10,
                entity="pipeline", number=None, stage="review", message="needs attention",
                details={"reason": "kill_failed"})
    stream.line(json.dumps(item))
    assert stream.incomplete and not stream.events


def test_replay_enriches_only_compatible_launch():
    stream = monitor.History("example/consumer")
    event = dict(schema_version=1, id="a", repo=stream.repo, ts=1, event="launch",
                 entity="pr", number=3, stage="review", engine="codex", dispatch_id="d",
                 details={"model": None, "effort": None}, message="launched")
    stream.line(json.dumps(event))
    stream.line(json.dumps(dict(event, details={"model": "m", "effort": "high"})))
    stream.line(json.dumps(event))
    assert len(stream.events) == 1 and not stream.incomplete
    assert stream.events[0]["details"]["model"] == "m"
    stream.line(json.dumps(dict(event, details={"model": "x", "effort": "high"})))
    assert stream.incomplete
    assert [e["generation"] for e in stream.events] == [0, 1]


def test_real_reader_restarts_same_inode_and_shutdown(target):
    logs = target / ".claude/worktrees/.tick-log"
    logs.mkdir(parents=True)
    path = logs / "tick-001.jsonl"
    row = dict(ts=10, pr=7, phase="dispatch", stage="review", action="launch", reason="",
               engine="codex", dispatch_id="d", details={})
    path.write_text(json.dumps(row) + "\n")
    collector = monitor.Collector(threading.Event())
    collector.start()
    try:
        until(lambda: collector.state().get("events") and collector.state().get("reader"))
        first = collector.follower
        first.kill()
        first.wait(timeout=2)
        until(lambda: collector.follower is not first and collector.state()["reader"])
        assert len(collector.state()["events"]) == 1
        second = collector.follower
        second.kill()
        second.wait(timeout=2)
        path.write_text(json.dumps(dict(row, pr=8)) + "\n")
        until(lambda: len(collector.state()["events"]) == 2)
        state = collector.state()
        assert [e["number"] for e in state["events"]] == [7, 8]
        assert len({e["id"] for e in state["events"]}) == 1
        assert state["incomplete"]
        assert not list(logs.glob("*cursor*"))
    finally:
        collector.close()
    assert collector.follower.poll() is not None


def test_shutdown_bounds_unresponsive_follower(target, monkeypatch):
    monkeypatch.setattr(monitor, "FOLLOW", ["bash", "-c", "trap '' TERM; echo ready >&2; sleep 40"])
    collector = monitor.Collector(threading.Event())
    collector.start()
    until(lambda: collector.follower is not None)
    time.sleep(0.1)
    start = time.monotonic()
    collector.close()
    assert time.monotonic() - start < 3 and collector.follower.poll() is not None


@pytest.mark.parametrize("kind, labels, children, actor, closing, expected", [
    ("pr", ["planned", "implemented"], 0, None, [], "Unsupported workflow label"),
    ("pr", ["available"], 0, None, [], "Unsupported workflow label"),
    ("issue", ["reviewing"], 0, None, [], "Unsupported workflow label"),
    ("issue", ["available"], 0, "me", [("other/repo", 6)], "Conflicting labels"),
    ("issue", ["available"], 0, "someone", [], "Conflicting labels"),
    ("issue", [], 2, None, [], "Planning"),
    ("issue", ["available"], 2, "me", [], "Conflicting labels"),
    ("issue", ["available"], 0, "me", [], "Queued"),
    ("issue", ["available"], 0, None, [], "Unknown"),
    ("issue", ["available"], None, "me", [], "Unknown"),
    ("pr", ["reviewing", "revised"], 0, None, [], "Reviewing"),
    ("pr", ["implemented", "revised"], 0, None, [], "Conflicting labels"),
    ("pr", ["revised"], 0, None, [], "Awaiting review"),
    ("pr", ["goal", "needs-human-decision"], 0, None, [], "Needs decision"),
    ("issue", ["expired"], 0, None, [], "Parked"),
])
def test_stage_order(kind, labels, children, actor, closing, expected):
    item = dict(kind=kind, labels=["ai:" + v for v in labels], children=children,
                actor=actor, closing=closing)
    assert monitor.stage(item, "me") == expected


def test_graphql_reads_and_standalone_configuration(target, monkeypatch):
    monkeypatch.setenv("PIPELINE_TRUSTED_AUTHOR", "alice")
    shim = target.parent / "gh"
    shim.write_text("""#!""" + sys.executable + """
import json, sys
if 'graphql' in sys.argv:
    query = sys.argv[-1]
    assert 'mutation' not in query
    assert 'LABELED_EVENT' in query and 'closedByPullRequestsReferences' in query
    assert 'closingIssuesReferences' in query and query.count('timelineItems') == 2
    def page(nodes):
        return dict(nodes=nodes, pageInfo=dict(hasNextPage=False, endCursor=None))
    def issue(actor, prs):
        return dict(closedByPullRequestsReferences=page(prs),
                    timelineItems=page([dict(actor=dict(login=actor), label=dict(name='ai:available'))]))
    def ref(n):
        return dict(number=n, repository=dict(nameWithOwner='example/consumer'), state='OPEN')
    print(json.dumps(dict(data=dict(repository=dict(i1=issue("alice", [ref(3)]),
          i2=issue("bob", []), p3=dict(closingIssuesReferences=page([ref(1)])))))))
else:
    def issue(n, children=0):
        return dict(number=n, title='item', labels=[dict(name='ai:available')],
                    sub_issues_summary=dict(total=children), user=dict(login='someone'))
    print(json.dumps([[issue(1), issue(2)], [dict(issue(3), pull_request={},
          labels=[dict(name='ai:implemented')]), dict(issue(4, 1), labels=[])]]))
""")
    collector = monitor.Collector(threading.Event())
    collector.start()
    try:
        until(lambda: collector.state().get("items"))
        state = collector.state()
        items = state["items"]
        assert items["issue-1"]["stage"] == items["issue-2"]["stage"] == "Conflicting labels"
        assert items["issue-2"]["actor"] == "bob"
        assert items["issue-4"]["stage"] == "Planning"
        assert items["pr-3"]["stage"] == "Awaiting review"
        assert items["pr-3"]["issues"] == [1]
        assert state["operator"] == "alice"
        assert "eligible" not in json.dumps(items) and "cooldown_domain" not in json.dumps(state)
    finally:
        collector.close()


@pytest.mark.parametrize("stage, known, level", [
    ("Awaiting review", True, "alarm"), ("Ready for you", True, "warning"),
    ("Awaiting review", False, "unknown"),
])
def test_killed_loop_uses_current_pickups_in_recorded_scope(stage, known, level):
    tick = dict(evidence_state="STALE", tick_state={"status": "ok", "queue": "false"},
                scope={"mode": "full", "targets": []})
    loop = dict(schema_version=1, state="not_running", record_present=True, reason="process_dead",
                source_health={"record": "readable", "process": "dead"},
                record={"scope": {"mode": "only", "targets": ["#121"]}})
    gh = dict(items={"pr-122": {"stage": stage}, "issue-9": {"stage": "Queued"}},
              expansion={"#121": [("example/consumer", 122)]})
    state = monitor.schedule(tick, loop, [], gh if known else None, "example/consumer")
    assert state["level"] == level
    assert state["waiting"] == (int(stage == "Awaiting review") if known else None)
    assert ("Cannot check" if not known else "Loop ended without cleanup") in state["text"]
    assert monitor.schedule(tick, loop, [{}], None, "")["level"] == "alarm"
    assert monitor.schedule(tick, dict(loop, state="unknown", reason="host_mismatch"),
                            [], gh, "example/consumer")["level"] == "warning"
    assert monitor.schedule(dict(tick, evidence_state="ended"), loop, [], gh, "")["level"] != "alarm"


@pytest.mark.parametrize("status, level, reconciles", [
    ("ok", "normal", True), ("PARTIAL", "warning", False), ("FAILED", "alarm", False),
    (None, "unknown", False),
])
def test_tick_outcome_during_new_tick_and_held_completion(status, level, reconciles):
    tick = dict(evidence_state="active", tick_started_at=20, tick_completed_at=None,
                tick_state={"status": status}, last_completed_tick_at=10)
    outcome = monitor.outcome(tick, [], True)
    assert outcome["level"] == level
    for classification in ("complete", "failed", "stale"):
        row = engine(classification)
        condition = monitor.condition(row, tick, outcome, held=True)
        assert (condition["level"] != "alarm") == reconciles
        if classification == "complete":
            assert "hold" in condition["text"].lower()
        assert monitor.condition(row, dict(tick, evidence_state="STALE"), outcome)["level"] == "alarm"


def test_crash_recovery_needs_strict_success_and_coverage():
    tick = dict(tick_state={"status": "PARTIAL"}, coverage={"complete": True},
                last_successful_tick_completion_at=9)
    events = [dict(event="crash", ts=10)]
    assert monitor.outcome(tick, events, True)["level"] == "alarm"
    for success in (None, 10):
        tick["last_successful_tick_completion_at"] = success
        assert "recovery unknown" in monitor.outcome(tick, events, True)["text"]
    tick["last_successful_tick_completion_at"] = 11
    assert monitor.outcome(tick, events, True)["level"] == "warning"
    assert monitor.outcome(tick, events, False)["level"] == "unknown"


@pytest.mark.parametrize("part", ["heartbeat", "completion", "result", "marker"])
def test_failed_nested_engine_health_suppresses_verdict(part):
    row = engine("complete")
    row["source_health"][part] = "malformed"
    result = monitor.condition(row, {}, {})
    assert result["level"] == "alarm" and part in result["text"]
    assert "Completed" not in result["text"]


def test_engine_snapshot_owns_stall_and_alarm():
    row = engine("live")
    row.update(label="quiet-90m", progress_source="heartbeat", progress_age_seconds=5400,
               deadline=1, identity="unknown")
    assert monitor.condition(row, {}, {})["level"] == "normal"
    row["label"] = "STALLED-90m"
    assert monitor.condition(row, {}, {})["level"] == "alarm"
    row.update(label="?", progress_source=None)
    assert monitor.condition(row, {}, {})["level"] == "unknown"
    row.update(label="-", progress_source="none")
    assert "no progress signal" in monitor.condition(row, {}, {})["text"]
    assert monitor.condition(engine("launching"), {}, {})["level"] == "unknown"
    assert monitor.condition(dict(engine("launching"), marker_mtime=1),
                             dict(last_completed_tick_at=2), {})["level"] == "alarm"


def test_attention_is_item_specific_and_reopens():
    fault = dict(event="attention", entity="pr", number=3, details={"reason": "kill_failed"})
    for recovery in ("launch", "review_handoff", "terminal", "requeued", "held_result_published"):
        end = dict(fault, event=recovery)
        assert "pr-3" in monitor.attention([fault, dict(end, number=4)])
        assert monitor.attention([fault, end]) == {}
        assert "pr-3" in monitor.attention([fault, end, fault])


def test_api_respects_real_marker_and_unknown_work(target):
    wt = target / ".claude/worktrees"
    path = wt / "issue-9"
    path.mkdir(parents=True)
    (path / "dispatch.json").write_text("{")
    tick = ROOT / "skills/tick/lib/tick.py"
    actual = json.loads(subprocess.check_output([sys.executable, "-B", tick, "engine-progress",
                                                "--wt-root", wt, "--json"]))
    collector = monitor.Collector(threading.Event())
    collector.start()
    try:
        until(lambda: collector.state().get("engines") and collector.state()["sources"]["GitHub"]["error"])
        state = collector.state()
        row = state["engines"][0]
        assert row["classification"] == actual["engines"][0]["classification"] is None
        assert state["loop"]["state"] == actual["loop_process"]["state"]
        assert row["condition"]["level"] == "alarm"
        assert state["counts"]["turn"] is None and state["counts"]["alarms"] is None
        assert any(a.get("key") == "issue-9" for a in state["alarms"])
        assert "GitHub" in state["unavailable"]
    finally:
        collector.close()


def test_version_and_source_failures_do_not_invent_zero():
    for loop in [{"schema_version": 2, "state": "running"}, {"schema_version": 1, "state": "exited"}]:
        state = base_state()
        state["loop"] = loop
        state["engines"] = state["items"] = None
        state["sources"]["Engines"]["error"] = "TimeoutExpired"
        monitor.project(state, None)
        assert state["loop"]["state"] == "unavailable"
        assert state["counts"]["engines"] is None and state["counts"]["queued"] is None


def test_project_joins_identity_alarms_and_partial_history():
    state = base_state()
    state["items"] = {"pr-8": dict(stage="Needs decision", kind="pr", issues=[7],
                                   labels=["ai:needs-human-decision"])}
    state["engines"] = [dict(engine("complete"), name="pr-8")]
    state["events"] = [dict(event="attention", entity="pr", number=8, details={"reason": "retry"})]
    monitor.project(state, {"items": state["items"]})
    assert state["counts"]["turn"] == 1
    assert state["counts"]["alarms"] == 1
    assert state["alarms"][0]["key"] == "pr-8"
    assert "hold" in state["engines"][0]["condition"]["text"].lower()
    assert state["items"]["pr-8"]["issues"] == [7]
    assert state["counts"]["queued"] == 0


def test_nested_loop_evidence_survives_failed_marker_scan(target, monkeypatch):
    def read(args, **kw):
        if "engine-progress" in args:
            return json.dumps(dict(schema_version=1, observed_at=time.time(), engines=[],
                                   loop_process=base_state()["loop"],
                                   source_health={"status": "unreadable", "error": "PermissionError"}))
        if "dispatch-scope" in args:
            return '{"schema_version":1,"observed_at":1,"source_health":{"status":"ok"}}'
        return real(args, **kw)

    real = monitor.command
    monkeypatch.setattr(monitor, "command", read)
    collector = monitor.Collector(threading.Event())
    collector.start()
    try:
        until(lambda: collector.state()["sources"]["Engines"]["error"])
        state = collector.state()
        assert state["loop"]["state"] == "running"
        assert state["engines"] is None
        assert state["tick"] is None
    finally:
        collector.close()


def test_health_rejects_malformed_item_and_version():
    stream = monitor.History("example/consumer")
    invalid = dict(schema_version=1, id="a", repo=stream.repo, ts=1, event="attention",
                   entity="pr", number=3, stage="review", engine="codex", dispatch_id="d",
                   details={"reason": []}, message="attention")
    stream.line(json.dumps(invalid))
    assert not stream.events and stream.incomplete
    assert monitor.process_evidence(dict(base_state()["loop"], schema_version=2))["state"] == "unavailable"


def test_failed_issue_link_read_keeps_rest_evidence(target, monkeypatch):
    shim = target.parent / "gh"
    shim.write_text("""#!/bin/sh
if [ "$2" = graphql ]; then echo 'rate limit' >&2; exit 1; fi
echo '[[{"number":9,"title":"needs help","labels":[{"name":"ai:needs-human-decision"}]},
        {"number":7,"title":"candidate","sub_issues_summary":{"total":0},"labels":[{"name":"ai:available"}]}]]'
""")
    collector = monitor.Collector(threading.Event())
    collector.start()
    try:
        until(lambda: collector.state()["sources"]["GitHub"]["status"] != "loading")
        state = collector.state()
        assert state["items"]["issue-9"]["stage"] == "Needs decision"
        assert state["items"]["issue-7"]["stage"] == "Unknown"
        assert state["counts"]["queued"] is None and state["counts"]["alarms"] is None
    finally:
        collector.close()


def test_first_github_read_expands_record_after_slow_local_scan(target, monkeypatch):
    """The first GET must not depend on which worker won the startup race."""
    import platform
    wt = target / ".claude/worktrees"
    record = wt / ".tick-state/loop.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps(dict(schema_version=1, invocation_id="old", pid=99999999,
                      process_start_time=100, recorded_at=200, host=platform.node(),
                      scope=dict(mode="only", targets=["#121"]))))
    log = wt / ".tick-log/tick-001.jsonl"
    log.parent.mkdir()
    log.write_text(json.dumps(dict(ts=300, pr=None, phase="summary", stage="",
                   action="tick_complete", reason="", details=dict(tick_state={"status": "ok"},
                   cadence=dict(next_wake_seconds=270, stop=False, reason="wait")))) + "\n")
    began = threading.Event()
    real = monitor.command

    def read(args, **kw):
        if "engine-progress" in args:
            began.wait(2)
            time.sleep(.15)
        if args[0] != "gh":
            return real(args, **kw)
        if "graphql" not in args:
            began.set()
            return '[[{"number":122,"pull_request":{},"title":"Fix","labels":[{"name":"ai:revised"}]}]]'
        page = {"hasNextPage": False}
        pr = dict(number=122, repository={"nameWithOwner": "example/consumer"}, state="OPEN")
        return json.dumps(dict(data=dict(repository=dict(
            i121={"closedByPullRequestsReferences": dict(nodes=[pr], pageInfo=page)},
            p122={"closingIssuesReferences": dict(nodes=[], pageInfo=page)}))))

    monkeypatch.setattr(monitor, "command", read)
    collector = monitor.Collector(threading.Event())
    collector.start()
    try:
        until(lambda: collector.state().get("tick") and collector.state().get("items")
              and collector.state()["engines"] is not None)
        state = collector.state()
        assert state["loop"]["state"] == "not_running" and state["loop"]["record_present"] is True
        assert state["tick"]["evidence_state"] == "STALE" and state["outcome"]["level"] == "normal"
        assert not state["engines"]
        assert state["schedule"]["level"] == "alarm" and state["schedule"]["waiting"] == 1
        assert sorted(p for p in wt.rglob("*") if p.is_file()) == [log, record]
    finally:
        collector.close()


def test_stop_reaps_hung_github_without_blocking_local_snapshots(target):
    pidfile = target.parent / "pid"
    shim = target.parent / "gh"
    shim.write_text('#!/bin/sh\necho $$ > ../pid\nexec sleep 16\n')
    collector = monitor.Collector(threading.Event())
    collector.start()
    try:
        until(lambda: pidfile.exists() and collector.state().get("tick"))
        assert collector.state()["sources"]["GitHub"]["status"] == "loading"
    finally:
        collector.close()
    with pytest.raises(ProcessLookupError):
        os.getpgid(int(pidfile.read_text()))


# --- Helpers ---


def base_state():
    return dict(repo="a/b", events=[], engines=[], items={}, records={}, incomplete=False,
                reader={"history_complete": True}, tick=dict(evidence_state="active", tick_started_at=2,
                tick_state={"status": "ok"}, source_health={"status": "ok"}),
                loop=dict(schema_version=1, state="running", reason="identity_verified",
                          record_present=True, source_health={"process": "verified", "record": "readable"}),
                sources={k: dict(status="ok", error=None) for k in ("GitHub", "Engines", "Tick", "Events")})


def engine(classification):
    return dict(classification=classification,
                source_health=dict(marker="ok", marker_mtime="ok", heartbeat="absent", result="ok", completion="absent"))


def until(check):
    end = time.monotonic() + 30
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.05)
    pytest.fail("timed out")


def wait_state(port, ready):
    end = time.monotonic() + 30
    while time.monotonic() < end:
        state = json.loads(request(port, "/api/state")[2])
        if ready(state):
            return state
        time.sleep(0.05)
    pytest.fail(str(state))


def request(port, path="/", method="GET", **headers):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        client.request(method, path, headers=headers)
        response = client.getresponse()
        return response.status, response.headers, response.read()
    finally:
        client.close()
