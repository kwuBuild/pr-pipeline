"""Read-only Mission Control boundaries and status rules."""
import contextlib
import errno
import http.client
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import monitor
import pipeline
import process_control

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


@pytest.fixture
def installs(target, monkeypatch):
    monkeypatch.delenv("PR_PIPELINE_HOME")
    monkeypatch.setenv("HOME", str(target.parent))
    old, new = (target.parent / name for name in ("old", "new"))
    for path, version in ((old, "0.9.0"), (new, "0.10.0")):
        shutil.copytree(ROOT / "skills", path / "skills", ignore=shutil.ignore_patterns("__pycache__"))
        manifest = path / ".claude-plugin/plugin.json"
        manifest.parent.mkdir()
        manifest.write_text(json.dumps(dict(version=version)))
        script = path / "skills/status/monitor.py"
        script.write_text(script.read_text().replace("UPDATE_INTERVAL = 180", "UPDATE_INTERVAL = 0.5"))
    subprocess.run(["bash", old / "skills/tick/install-launcher.sh"], check=True)
    launcher_dir = Path.home() / ".claude/pr-pipeline/bin"
    monkeypatch.setenv("PATH", str(launcher_dir) + os.pathsep + os.environ["PATH"])
    page = new / "skills/status/monitor.html"
    page.write_text(page.read_text().replace("Mission Control", "Updated monitor"))
    shim = target.parent / "claude"
    shim.write_text('#!/bin/sh\necho "$*" >> ../checks\ncat ../inventory\n')
    shim.chmod(0o755)
    select_install(old)
    return old, new


@pytest.mark.parametrize("remove_old", [False, True])
def test_installed_monitor_upgrades_once_and_keeps_port(target, installs, remove_old):
    old, new = installs
    (target.parent / "gh").write_text('#!/bin/sh\necho "$*" >> ../calls\necho "[[]]"\n')
    with subprocess.Popen(["pr-pipeline", "monitor", "--port", "0"], stdout=subprocess.PIPE,
                          text=True) as child:
        try:
            url = child.stdout.readline().strip()
            port = int(url.rsplit(":", 1)[1])
            before = wait_state(port, lambda s: s.get("tick") and s["reader"] and s["items"] == {})
            assert before["plugin_version"] == "0.9.0"
            assert before["page_id"].encode() in request(port)[2]
            if remove_old:
                shutil.rmtree(old)
            select_install(new)
            after = wait_state(port, lambda s: s.get("plugin_version") == "0.10.0" and s["tick"] and s["reader"])
            assert before["page_id"] != after["page_id"]
            assert b"Updated monitor" in request(port)[2]
            checks = target.parent / "checks"
            count = len(checks.read_text().splitlines())
            until(lambda: len(checks.read_text().splitlines()) >= count + 2)
            assert child.poll() is None
            assert (target.parent / "calls").read_text().count("issues?state=open") == 1
        finally:
            child.terminate()
            output, _ = child.communicate(timeout=6)
    assert output.splitlines() == [url]


def test_installed_monitor_keeps_idle_deadline_across_update(target, installs):
    _, new = installs
    # Simulate 65 seconds without a viewer during exec. Only the replacement
    # monitor sees this offset. The parent's wait still uses the real clock.
    script = new / "skills/status/monitor.py"
    script.write_text(script.read_text().replace("time.monotonic()", "(time.monotonic() + 65)"))
    with subprocess.Popen(["pr-pipeline", "monitor", "--port", "0", "--idle-exit", "60"],
                          stdout=subprocess.PIPE, text=True) as child:
        try:
            url = child.stdout.readline()
            assert url.startswith("http://127.0.0.1:")
            select_install(new)
            output, _ = child.communicate(timeout=30)
            assert child.returncode == 0 and output == url
        finally:
            child.kill()


def test_inherited_listener_works_without_acceptconn_and_keeps_waiting_connections(monkeypatch):
    class MacSocket(socket.socket):
        def getsockopt(self, level, option, *args):
            if (level, option) == (socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
                raise OSError(errno.ENOPROTOOPT, "Protocol not available")
            return super().getsockopt(level, option, *args)

    with socket.create_server(("127.0.0.1", 0)) as old:
        port = old.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=3) as waiting:
            handed = os.dup(old.fileno())
            os.set_inheritable(handed, True)
            monkeypatch.setattr(socket, "socket", MacSocket)
            with monitor.listen(port, handed) as server:
                assert server.server_port == port and not server.socket.get_inheritable()
                server.socket.settimeout(3)
                accepted, address = server.get_request()
                accepted.close()
                assert address == waiting.getsockname()


@pytest.mark.parametrize("wrong", ["address", "port", "connected", "datagram"])
def test_inherited_listener_refuses_another_socket(wrong):
    with socket.create_server(("0.0.0.0" if wrong == "address" else "127.0.0.1", 0)) as old:
        with socket.create_connection(("127.0.0.1", old.getsockname()[1]), timeout=3), \
                old.accept()[0] as connected, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as datagram:
            datagram.bind(("127.0.0.1", 0))
            # The last two have the expected address and port, but they are not listeners.
            handed = dict(connected=connected, datagram=datagram).get(wrong, old)
            port = handed.getsockname()[1] + (wrong == "port")
            with pytest.raises((ValueError, OSError)):
                monitor.listen(port, os.dup(handed.fileno()))


def test_update_rejects_a_candidate_removed_during_the_probe(tmp_path):
    updates = monitor.Updates("1.2.3")
    candidate = dict(version="1.2.4", python=sys.executable, script=str(tmp_path / "removed.py"))
    waits = iter([False, True])
    updates.watch(SimpleNamespace(stop=SimpleNamespace(wait=lambda _: next(waits)),
                                  run=lambda args: json.dumps(candidate)))
    assert updates.error and updates.restart is None


@pytest.mark.parametrize("revision", ["activated", "handed over", "pinned", "broken", "changed", "unlisted", "partial"])
def test_page_follows_only_an_activated_revision_of_the_live_loop(target, installs, monkeypatch, revision):
    """A page kept from an earlier loop moves with the loop, and keeps its port.

    Only an operator's own checkout stays. The launcher and the loop set the
    same variable to hand a selected install to the page.
    """
    old, new = installs
    (target.parent / "gh").write_text('#!/bin/sh\necho "$*" >> ../calls\necho "[[]]"\n')
    config = target.parent / "config.toml"
    config.write_text('[operator]\nlogin = "octocat"\n')
    monkeypatch.setenv("PR_PIPELINE_CONFIG", str(config))
    page = old / "skills/status/monitor.py"
    page.write_text(page.read_text().replace("LOOP_INTERVAL = 15", "LOOP_INTERVAL = 0.5"))
    sha = "a" * 40
    copy = target.parent / "channels/revisions" / sha
    shutil.copytree(new, copy)
    for manifest in (".claude-plugin/plugin.json", "plugin.json"):
        (copy / manifest).write_text(json.dumps(dict(name="pr-pipeline", version="0.10.0")))
    if revision == "broken":
        (copy / "skills/tick/lib/tick.py").write_text("raise SystemExit(1)")
    checks = json.loads((copy / monitor.channels.POLICY_PATH).read_text())["checks"]
    listed = {} if revision == "unlisted" else {
        sha: dict(version="0.10.0", digest=monitor.channels.tree_digest(copy), evidence=dict(
            edge=dict(verified_at="2026-12-31T00:00:00+00:00", checks=checks[:1] if revision == "partial" else checks)))}
    if revision in ("handed over", "pinned"):
        monkeypatch.setenv("PR_PIPELINE_HOME", str(old))
    if revision == "handed over":
        monkeypatch.setenv("PR_PIPELINE_SELECTED", str(old))
    if revision == "changed":
        (copy / "skills/tick/SKILL.md").write_text("edited")
    (target.parent / "channels/state.json").write_text(json.dumps(dict(
        schema_version=1, channels={}, revisions=listed)))
    record = target / ".claude/worktrees/.tick-state/loop.json"
    record.parent.mkdir(parents=True)
    with subprocess.Popen([sys.executable, page, "--port", "0"], stdout=subprocess.PIPE,
                          text=True) as child:
        try:
            port = int(child.stdout.readline().strip().rsplit(":", 1)[1])
            assert wait_state(port, lambda s: s.get("tick"))["plugin_version"] == "0.9.0"
            record.write_text(json.dumps(dict(
                schema_version=1, invocation_id="test", pid=os.getpid(), host=platform.node(),
                process_start_time=process_control.get_process_start_time(os.getpid()),
                recorded_at=time.time(), scope=dict(mode="full", targets=[]), revision=sha)))
            if revision in ("activated", "handed over"):
                wait_state(port, lambda s: s.get("plugin_version") == "0.10.0" and s["tick"])
                assert b"Updated monitor" in request(port)[2]
                return
            if revision in ("broken", "changed", "partial"):
                state = wait_state(port, lambda s: s.get("update_error"))
                assert "another pr-pipeline revision" in state["update_error"]
            else:
                wait_state(port, lambda s: (s.get("loop") or {}).get("state") == "running")
                time.sleep(2)
                state = json.loads(request(port, "/api/state")[2])
                assert state["update_error"] is None
            assert state["plugin_version"] == "0.9.0"
        finally:
            child.kill()


@pytest.mark.parametrize("failure", ["inventory", "broken", "malformed", "single", "buffered", "clock", "checkout"])
def test_failed_update_keeps_monitor_and_checkout_skips_checks(target, installs, failure):
    old, new = installs
    env = os.environ.copy()
    if failure == "checkout":
        env["PR_PIPELINE_HOME"] = str(old)
    if failure == "broken":
        (new / "skills/tick/lib/tick.py").write_text("raise SystemExit(1)")
    live_marker(target / ".claude/worktrees")
    if failure in ("malformed", "single"):
        args = [sys.executable, old / "skills/tick/lib/tick.py", "engine-progress",
                "--wt-root", target / ".claude/worktrees", "--json"]
        reply = subprocess.check_output(args, text=True).strip()
        if failure == "malformed":
            reply = malformed_engine_reply(reply)
        script = f"import sys\nfor line in sys.stdin:\n    print({reply!r}, flush=True)\n"
        if failure == "single":
            script += "    break\n"
        (new / "skills/tick/lib/tick.py").write_text(script)
    if failure in ("buffered", "clock"):
        # Keep the engine responder and the candidate monitor's imports intact.
        lib = new / "skills/tick/lib/pipeline.py"
        if failure == "buffered":
            env.pop("PYTHONUNBUFFERED", None)
            lib.write_text(lib.read_text().replace("allow_nan=False), flush=True)",
                           "allow_nan=False), flush=sys.argv[1] != 'dispatch-scope')"))
        else:
            lib.write_text(lib.read_text().replace('"last_completed_tick_at": last_completed',
                                                   '"last_completed_tick_at": 10000000000000'))
    before = tree_state(target, old, new)
    with subprocess.Popen(["pr-pipeline", "monitor", "--port", "0"], stdout=subprocess.PIPE,
                          env=env, text=True) as child:
        try:
            port = int(child.stdout.readline().strip().rsplit(":", 1)[1])
            initial = wait_state(port, lambda s: s.get("tick") and s["reader"] and s["engines"])
            if failure == "inventory":
                (target.parent / "inventory").write_text("[]")
            else:
                select_install(new)
            state = wait_state(port, lambda s: s["plugin_version"] != "0.9.0" or (
                s["tick"] and s["tick"]["observed_at"] > initial["tick"]["observed_at"]
                and (failure == "checkout" or s["update_error"])))
            assert state["plugin_version"] == "0.9.0"
            assert bool(state["update_error"]) == (failure != "checkout")
            assert state["engines"][0]["identity"] == "matched"
            assert b"Mission Control" in request(port)[2]
            assert (target.parent / "checks").exists() == (failure != "checkout")
        finally:
            child.terminate()
            output, _ = child.communicate(timeout=6)
    assert not output
    assert tree_state(target, old, new) == before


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


def test_occupied_port_gives_one_line_before_any_collection(target):
    with socket.create_server(("127.0.0.1", 0)) as occupied:
        port = str(occupied.getsockname()[1])
        result = subprocess.run(["pr-pipeline", "monitor", "--port", port], capture_output=True,
                                text=True, timeout=30)
    assert result.returncode != 0
    assert result.stdout == ""
    assert len(result.stderr.splitlines()) == 1 and "Traceback" not in result.stderr
    assert port in result.stderr and "--port 0" in result.stderr
    assert not (target.parent / "calls").exists()


def test_background_starters_share_one_collector(target):
    port = free_port()
    command = ["pr-pipeline", "monitor", "--background", "--port", str(port), "--idle-exit", "5"]
    starters = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for _ in range(3)]
    results = [child.communicate(timeout=30) for child in starters]
    assert results == [(f"http://127.0.0.1:{port}\n", "")] * 3
    assert b"Mission Control" in request(port)[2]
    until(lambda: not listening(port))
    assert (target.parent / "calls").read_text().count("issues?state=open") == 1


@pytest.mark.parametrize("start", [8765, 0])
def test_background_exhaustion_never_launches_outside_the_range(target, monkeypatch, capsys, start):
    ports = []

    def occupied(port, *args):
        ports.append(port)
        return {}

    monkeypatch.setattr(monitor, "served_target", occupied)
    for _ in range(2):
        with pytest.raises(SystemExit, match="No free port"):
            monitor.background(start, 2)
    assert ports == list(range(8765, 8775)) * 2
    assert capsys.readouterr().out == ""
    assert not (target.parent / "calls").exists()


def test_background_rechecks_the_winner_after_losing_a_bind(target, monkeypatch, capsys):
    port = free_port()
    actual = socket.create_server
    winner = []

    def race(address, **kwargs):
        if address == ("127.0.0.1", port) and not winner:
            page = monitor.listen(port, None)
            page.target = dict(root=str(target.resolve() / ".claude/worktrees"),
                               repo="example/consumer", host=platform.node())
            winner.append(page)
            threading.Thread(target=page.serve_forever).start()
        return actual(address, **kwargs)

    monkeypatch.setattr(socket, "create_server", race)
    try:
        monitor.background(port, 2)
        assert winner and capsys.readouterr().out == f"http://127.0.0.1:{port}\n"
        assert not (target.parent / "calls").exists()
    finally:
        for page in winner:
            page.shutdown()
            page.server_close()


@pytest.mark.parametrize("local", [True, False])
def test_background_checks_slow_and_forwarded_pages(target, local):
    class Page(monitor.BaseHTTPRequestHandler):
        def do_GET(self):
            if local:
                time.sleep(1.5)
            data = dict(root=str(target.resolve() / ".claude/worktrees"), repo="example/consumer",
                        host=platform.node() if local else "other-machine")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

    with monitor.MonitorServer(("127.0.0.1", 0), Page) as page:
        port = page.server_port
        worker = threading.Thread(target=page.serve_forever)
        worker.start()
        try:
            result = subprocess.run(["pr-pipeline", "monitor", "--background", "--port", str(port),
                                     "--idle-exit", "2"], capture_output=True, text=True, timeout=30)
        finally:
            page.shutdown()
            worker.join()
    assert result.returncode == 0, result.stderr
    chosen = int(result.stdout.strip().rsplit(":", 1)[1])
    if local:
        assert chosen == port
        assert not (target.parent / "calls").exists()
    else:
        assert chosen != port and b"Mission Control" in request(chosen)[2]
        until(lambda: not listening(chosen))


def test_discovery_deadline_bounds_the_whole_response():
    identity = dict(root="/checkout", repo="example/consumer", host=platform.node())
    finished = threading.Event()

    class Stream(monitor.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            try:
                # Each read makes progress before the socket timeout. The
                # completed identity still arrives after the probe deadline.
                for _ in range(80):
                    self.wfile.write(b" ")
                    time.sleep(0.05)
                finished.set()
                self.wfile.write(json.dumps(identity).encode())
            except OSError:
                pass  # The launcher stopped reading.

    with monitor.MonitorServer(("127.0.0.1", 0), Stream) as page:
        worker = threading.Thread(target=page.handle_request)
        worker.start()
        try:
            assert monitor.served_target(page.server_port, identity, timeout=0.5) == {}
            assert not finished.is_set(), "discovery waited for the stream to finish"
        finally:
            worker.join()


def test_background_discovery_only_keeps_the_selected_checkout_alive(target):
    other = target.parent / "other"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "remote", "add", "origin",
                    "https://github.com/example/consumer.git"], check=True)
    port = free_port()
    command = ["pr-pipeline", "monitor", "--background", "--port", str(port), "--idle-exit", "4"]
    first = subprocess.check_output(command, text=True, timeout=30)
    second = subprocess.check_output(command, text=True, cwd=other, timeout=30)
    assert first != second
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        time.sleep(1)
        assert subprocess.check_output(command, text=True, cwd=other, timeout=30) == second
    assert not listening(port)
    chosen = int(second.strip().rsplit(":", 1)[1])
    assert listening(chosen)
    until(lambda: not listening(chosen))


def test_monitor_bind_needs_no_reverse_lookup(monkeypatch):
    monkeypatch.setattr(socket, "getfqdn", lambda *_: pytest.fail("reverse lookup"))
    with monitor.listen(0, None) as server:
        assert server.server_port == server.socket.getsockname()[1]


def test_background_start_timeout_is_final(target, monkeypatch):
    attempts = []

    def timeout(*args, **kwargs):
        attempts.append(args)
        return None, "The monitor did not start within 10 seconds."

    monkeypatch.setattr(monitor, "launch", timeout)
    with pytest.raises(SystemExit, match="within 10 seconds"):
        monitor.background(free_port(), 5)
    assert len(attempts) == 1


def test_background_monitor_is_reused_and_exits_when_idle(target):
    port = free_port()
    command = ["pr-pipeline", "monitor", "--background", "--port", str(port), "--idle-exit", "5"]
    # A captured pipe also proves that the server does not hold its launcher's output open.
    first, second = (subprocess.run(command, capture_output=True, text=True, timeout=30) for _ in range(2))
    assert (first.returncode, first.stderr) == (0, "")
    assert first.stdout == second.stdout == f"http://127.0.0.1:{port}\n"
    assert b"Mission Control" in request(port)[2]
    until(lambda: not listening(port))
    assert not (target / ".claude").exists()


@pytest.mark.parametrize("listen", [True, False])
def test_background_monitor_skips_a_port_that_serves_something_else(target, listen):
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        if listen:
            occupied.listen()
        port = occupied.getsockname()[1]
        result = subprocess.run(["pr-pipeline", "monitor", "--background", "--port", str(port),
                                 "--idle-exit", "1"], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    chosen = int(result.stdout.strip().rsplit(":", 1)[1])
    assert chosen != port and b"Mission Control" in request(chosen)[2]
    until(lambda: not listening(chosen))


def test_background_monitor_reports_an_unusable_target(target, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = subprocess.run(["pr-pipeline", "monitor", "--background"], capture_output=True,
                            text=True, timeout=30)
    assert result.returncode != 0 and result.stdout == ""
    assert result.stderr.strip() and "Traceback" not in result.stderr and "usage:" not in result.stderr


def test_idle_monitor_waits_for_the_recorded_loop_to_end(target):
    record = target / ".claude/worktrees/.tick-state/loop.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps(dict(
        schema_version=1, invocation_id="test", pid=os.getpid(), host=platform.node(),
        process_start_time=process_control.get_process_start_time(os.getpid()),
        recorded_at=time.time(), scope=dict(mode="full", targets=[]))))
    with subprocess.Popen(["pr-pipeline", "monitor", "--port", "0", "--idle-exit", "8"],
                          stdout=subprocess.PIPE, text=True) as child:
        try:
            port = int(child.stdout.readline().strip().rsplit(":", 1)[1])
            wait_state(port, lambda s: (s.get("loop") or {}).get("state") == "running")
            with pytest.raises(subprocess.TimeoutExpired):
                child.wait(timeout=12)
            record.unlink()
            assert child.wait(timeout=40) == 0
        finally:
            child.kill()


def test_two_tabs_share_reads_and_failed_github_is_unknown(server, target):
    state = wait_state(server, lambda s: s.get("sources", {}).get("GitHub", {}).get("error")
                       and s.get("sources", {}).get("Engines", {}).get("at"))
    assert state["items"] is None
    assert state["engines"] == []
    assert state["loop"]["reason"] == "record_missing"
    assert state["counts"]["alarms"] is state["counts"]["tasks"] is None
    assert {"source": "GitHub", "text": "GitHub read failed"} in state["alarms"]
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


@pytest.mark.parametrize("engines", [True, False])
def test_snapshot_protocol_reuses_observer_and_matches_command(target, engines):
    root = target / ".claude/worktrees"
    args = ([monitor.LIB / "tick.py", "engine-progress", "--wt-root", root] if engines else
            [monitor.LIB / "pipeline.py", "dispatch-scope", "--log-dir", root / ".tick-log"])
    with subprocess.Popen([sys.executable, *args, "--json-lines"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as proc, selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        try:
            for active in (False, True):
                if active:
                    live_marker(root)
                    log = root / ".tick-log/tick-001.jsonl"
                    log.parent.mkdir()
                    log.write_text(json.dumps(dict(ts=100, pr=None, phase="startup", stage="",
                                   action="startup_context", reason="", details={})) + "\n")
                proc.stdin.write(b"\n")
                proc.stdin.flush()
                assert selector.select(12)
                reply = json.loads(proc.stdout.readline())
                once = json.loads(subprocess.check_output([sys.executable, *args, "--json"]))
                for value in (reply, once):
                    del value["observed_at"]
                    if engines:
                        del value["loop_process"]["observed_at"]
                    if active and engines:
                        row, = value["engines"]
                        assert (row["classification"], row["identity"]) == ("live", "matched")
                        del row["observed_at"], row["progress_age_seconds"]
                    if active and not engines:
                        assert value["tick_started_at"] == 100
                assert reply == once
            proc.stdin.close()
            assert proc.wait(timeout=3) == 0
        finally:
            proc.kill()


@pytest.mark.parametrize("failure", ["hang", "kill", "invalid", "malformed"])
def test_collector_replaces_only_failed_helper_and_reaps_both(target, monkeypatch, failure):
    collector = monitor.Collector(threading.Event())
    collector.start()
    try:
        until(lambda: collector.state()["tick"] and collector.state()["engines"] == [])
        engines = collector.helpers["Engines"]
        first = engines.proc
        tick = collector.helpers["Tick"].proc
        at = collector.sources["Engines"]["at"]
        live_marker(collector.root)
        until(lambda: collector.state()["engines"])
        assert collector.state()["engines"][0]["classification"] == "live"
        assert collector.sources["Engines"]["at"] > at and engines.proc is first
        tick_at = collector.sources["Tick"]["at"]
        if failure == "hang":
            os.kill(first.pid, signal.SIGSTOP)
            until(lambda: collector.state()["sources"]["Engines"].get("stale"))
        elif failure == "kill":
            first.kill()
        else:
            request = engines.request

            def invalid():
                monkeypatch.setattr(engines, "request", request)
                if failure == "malformed":
                    return malformed_engine_reply(request())
                return b'{"schema_version":2}\n'

            monkeypatch.setattr(engines, "request", invalid)
        until(lambda: collector.state()["sources"]["Engines"]["error"])
        state = collector.state()
        assert state["engines"] is None
        assert dict(source="Engines", text="Engines read failed") in state["alarms"]
        assert state["tick"] and not state["sources"]["Tick"].get("stale")
        until(lambda: collector.state()["engines"] and collector.sources["Tick"]["at"] > tick_at)
        assert first.poll() is not None and engines.proc is not first
        assert collector.helpers["Tick"].proc is tick and tick.poll() is None
        replacement = engines.proc
    finally:
        collector.close()
    assert replacement.poll() is not None and tick.poll() is not None


def test_damaged_marker_preserves_polling_and_candidate_admission(target, installs):
    root = target / ".claude/worktrees"
    live_marker(root)
    marker = json.loads((root / "pr-7/dispatch.json").read_text())
    record = root / ".tick-state/loop.json"
    record.parent.mkdir()
    collector = monitor.Collector(threading.Event())
    record.write_text(json.dumps(dict(schema_version=1, invocation_id="loop", host=collector.host,
                      pid=marker["pid"], process_start_time=marker["start_time"], recorded_at=time.time(),
                      scope=dict(mode="full", targets=[]))))
    collector.start()
    try:
        until(lambda: collector.state()["engines"])
        reader = collector.helpers["Engines"]
        first = reader.proc
        path = root / "pr-8/dispatch.json"
        path.parent.mkdir()
        path.write_text(json.dumps(dict(marker, pr_number=8, dispatch_id="review-8", deadline=10**13)))
        until(lambda: collector.state()["sources"]["Engines"]["status"] != "ok")
        state = collector.state()
        assert state["sources"]["Engines"]["status"] == "degraded"
        assert state["loop"]["state"] == "running"
        good, bad = state["engines"]
        assert (good["name"], good["classification"], good["identity"]) == ("pr-7", "live", "matched")
        assert bad["name"] == "pr-8" and bad["condition"]["kind"] == "engine_evidence"
        assert reader.proc is first and first.poll() is None
        select_install(installs[1])
        candidate = monitor.command(["pr-pipeline", "monitor", "--check-update", "0.9.0"])
        assert json.loads(candidate)["version"] == "0.10.0"
    finally:
        collector.close()


def test_tick_clock_failure_replaces_only_tick_reader(target, monkeypatch):
    collector = monitor.Collector(threading.Event())
    collector.start()
    try:
        until(lambda: collector.state()["tick"] and collector.state()["engines"] == [])
        tick = collector.helpers["Tick"]
        first, peer = tick.proc, collector.helpers["Engines"].proc
        at = collector.sources["Engines"]["at"]
        previous = collector.state()["tick"]
        request = tick.request

        def invalid():
            return json.dumps(dict(json.loads(request()), last_completed_tick_at=10**13))

        monkeypatch.setattr(tick, "request", invalid)
        until(lambda: collector.state()["tick"] != previous)
        state = collector.state()
        assert state["tick"] is None
        assert dict(source="Tick", text="Tick read failed") in state["alarms"]
        assert state["engines"] == [] and first.poll() is not None
        monkeypatch.setattr(tick, "request", request)
        until(lambda: collector.state()["tick"] and collector.sources["Engines"]["at"] > at)
        assert tick.proc is not first and collector.helpers["Engines"].proc is peer
    finally:
        collector.close()


@pytest.mark.parametrize("source,fields", [
    ("Engines", ("observed_at", "marker_mtime", "start_time", "deadline", "progress_at")),
    ("Tick", ("tick_started_at", "tick_completed_at", "next_wake_at", "last_completed_tick_at",
              "last_successful_tick_completion_at")),
])
def test_snapshot_clock_range_preserves_unknowns_and_durations(tmp_path, source, fields):
    reader = monitor.snapshot_readers(threading.Event(), tmp_path)[source]
    state = base_state()
    data = dict(schema_version=1, observed_at=1, source_health={"status": "ok"})
    if source == "Engines":
        record = dict(engine("live"), name="pr-7", label="quiet-1m",
                      effective_threshold_seconds=10**13, progress_age_seconds=10**13)
        data.update(engines=[record], loop_process=state["loop"])
    else:
        data.update(state["tick"], coverage={"complete": True})
        record = data
    for field in fields:
        for value in (None, 0, 1760000000.5, 253402300799.5):
            record[field] = value
            assert reader.decode(json.dumps(data)) == data
        for value in (10**13, -1, 253402300800, False):
            record[field] = value
            with pytest.raises(ValueError):
                reader.decode(json.dumps(data))
        del record[field]


def test_snapshot_decoder_checks_nested_projection_inputs(target):
    root = target / ".claude/worktrees"
    live_marker(root)
    readers = monitor.snapshot_readers(threading.Event(), root)
    engines, tick = readers["Engines"], readers["Tick"]
    try:
        scan, evidence = engines.read(), tick.read()
    finally:
        engines.close()
        tick.close()

    row, = scan["engines"]
    loop = scan["loop_process"]
    for bad_row in (dict(row, label=["quiet"]), dict(row, classification={}), dict(row, progress_age_seconds=False),
                    dict(row, source_health=dict(row["source_health"], marker=[]))):
        with pytest.raises(ValueError):
            engines.decode(json.dumps(dict(scan, engines=[bad_row])))
    for change in (dict(record_present="yes"), dict(source_health={"process": []})):
        with pytest.raises(ValueError):
            engines.decode(json.dumps(dict(scan, loop_process=dict(loop, **change))))
    for record in ("unknown", {"scope": "full"}, {"scope": {"mode": "only", "targets": [7]}}):
        with pytest.raises(ValueError):
            engines.decode(json.dumps(dict(scan, loop_process=dict(loop, record=record))))

    for change in (dict(tick_state={"status": []}), dict(coverage={"complete": "false"}),
                   dict(next_wake_at={}), dict(source_health={"status": "unreadable", "error": 1}),
                   dict(completion_source_log=[]), dict(scope={"resolution": []}),
                   dict(scope="full"), dict(scope={"mode": "only", "items": [7]}),
                   dict(evidence_state="ended", loop_stop={"reason": {}}),
                   dict(evidence_state="ended", cadence=["stopped"])):
        with pytest.raises(ValueError):
            tick.decode(json.dumps(dict(evidence, **change)))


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


@pytest.mark.parametrize("name, content", [
    ("issue-1-attempts", "1"),
    (".engine-cooldowns", None),
    (".engine-cooldowns/codex.json", '{"domain":"codex","reason":"rate","until":2}'),
])
def test_snapshot_reports_state_whose_symlink_check_fails(target, tmp_path, monkeypatch, name, content):
    real = tmp_path / "real"
    if content is None:
        real.mkdir()
        (real / "codex.json").write_text('{"domain":"codex","reason":"rate","until":2}')
    else:
        real.write_text(content)
    link = target / ".claude/worktrees" / name
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    fail_symlink_check(monkeypatch, link)

    state = monitor.observations(target / ".claude/worktrees")

    assert not state["cooldowns"] and not any(state["counters"].values())
    assert ("codex.json" if "cooldowns" in name else name) in state["errors"]


def test_snapshot_does_not_report_an_unchecked_root_as_empty(target, tmp_path, monkeypatch):
    root = target / ".claude/worktrees"
    root.parent.mkdir(parents=True, exist_ok=True)
    root.symlink_to(tmp_path / "missing")
    fail_symlink_check(monkeypatch, root)

    with pytest.raises(OSError, match="lstat failed"):
        monitor.observations(root)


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
    assert [e["generation"] for e in [*stream.superseded.values(), *stream.events]] == [0, 1]
    assert len(stream.events) == 1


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
        until(lambda: collector.state().get("superseded"))
        state = collector.state()
        observations = state["superseded"] + state["events"]
        assert [e["number"] for e in observations] == [7, 8]
        assert len({e["id"] for e in observations}) == 1
        assert [e["generation"] for e in observations] == [0, 1]
        assert len(state["events"]) == 1
        assert state["incomplete"]
        assert not list(logs.glob("*cursor*"))
    finally:
        collector.close()
    assert collector.follower.poll() is not None


def test_monitor_counts_attention_after_log_inode_reuse(target):
    (target.parent / "gh").write_text('#!/bin/sh\necho "[[]]"\n')
    logs = target / ".claude/worktrees/.tick-log"
    logs.mkdir(parents=True)
    old, new = logs / "tick-001.jsonl", logs / "tick-002.jsonl"
    launch = dict(ts=1, pr=7, phase="dispatch", stage="review", action="launch", reason="",
                  engine="codex", dispatch_id="d1")
    old.write_text(json.dumps(launch) + "\n")
    collector = monitor.Collector(threading.Event())
    collector.start()
    try:
        until(lambda: collector.state()["counts"]["alarms"] == 0 and collector.state()["events"])
        # Give the next log the same inode and first record offset.
        old.rename(new)
        new.write_text(json.dumps(dict(launch, ts=2, pr=8, phase="harvest", action="kill_failed",
                                       reason="termination failed", dispatch_id="d2")) + "\n")
        until(lambda: "pr-8" in collector.state()["attention"])
        state = collector.state()
        assert state["counts"]["alarms"] == 1
        assert state["alarms"][0]["key"] == "pr-8"
        assert not state["superseded"]
    finally:
        collector.close()


def test_rotation_and_restart_replace_the_retained_window(target):
    logs = target / ".claude/worktrees/.tick-log"
    logs.mkdir(parents=True)
    old, new = logs / "tick-001.jsonl", logs / "tick-002.jsonl"
    result = dict(ts=10, pr=7, phase="harvest", stage="review", action="engine_result_summary",
                  reason="", engine="codex", dispatch_id="d", details={"duration_ms": 1000})
    # The alarm and a retained launch share a timestamp. A time cutoff alone
    # cannot distinguish them. The second result is a suppressed harvest retry.
    old.write_text(json.dumps(result) + "\n" + json.dumps(dict(
        result, ts=11, action="kill_failed", reason="kill_failed", details={})) + "\n")
    new.write_text(json.dumps(dict(result, ts=11, pr=8, action="launch", details={})) +
                   "\n" + json.dumps(dict(result, ts=12)) + "\n")
    collector = monitor.Collector(threading.Event())
    collector.start()
    try:
        until(lambda: len(collector.state()["events"]) == 3)
        assert collector.state()["attention"] == {"pr-7": ["kill_failed"]}
        old.unlink()
        until(lambda: (collector.state()["reader"] or {}).get("oldest_retained_at") == 11)
        assert not collector.state()["attention"]
        first = collector.follower
        first.kill()
        first.wait(timeout=2)
        until(lambda: collector.follower is not first and collector.state()["reader"])
        state = collector.state()
        assert state["reader"]["oldest_retained_at"] == 11
        assert [e["ts"] for e in state["events"]] == [11, 12]
        assert sum(e["details"]["duration_ms"] for e in state["events"] if e["event"] == "result") == 1000
        assert not state["attention"] and not state["incomplete"]
        new.unlink()
        until(lambda: collector.state()["reader"]["status"] == "empty")
        assert not collector.state()["events"] and not collector.history.latest
    finally:
        collector.close()


def test_reader_restart_does_not_clear_failure_until_a_successful_poll(target, monkeypatch):
    marker = target / "retry"
    monkeypatch.setattr(monitor, "FOLLOW", ["bash", "-c", """
if [[ ! -e retry ]]; then echo "$$" > retry; exit 1; fi
touch waiting
while [[ -e retry ]]; do sleep .05; done
exec "$@"
""", "reader", *monitor.FOLLOW])
    collector = monitor.Collector(threading.Event())
    collector.start()
    try:
        until(lambda: marker.exists() and collector.history.error)
        # Popen can return before the replacement checks the retry marker.
        first_pid = int(marker.read_text())
        until(lambda: collector.follower.pid != first_pid and (target / "waiting").exists())
        alarm = dict(source="Events", text="Events read failed")
        assert alarm in collector.state()["alarms"]
        marker.unlink()
        until(lambda: collector.state()["sources"]["Events"]["status"] == "absent")
        assert alarm not in collector.state()["alarms"]
    finally:
        collector.close()


def test_shutdown_bounds_unresponsive_follower(target, monkeypatch):
    monkeypatch.setattr(monitor, "FOLLOW", ["bash", "-c", "trap '' TERM; echo ready >&2; sleep 40"])
    collector = monitor.Collector(threading.Event())
    collector.start()
    until(lambda: collector.follower is not None)
    time.sleep(0.1)
    start = time.monotonic()
    collector.close()
    assert time.monotonic() - start < 3 and collector.follower.poll() is not None


def test_incomplete_or_failed_poll_never_replaces_the_last_window():
    collector = monitor.Collector(threading.Event())
    collector.repo = "example/consumer"
    collector.history = monitor.History(collector.repo)
    fault = attention_event("pr", "review")
    end = dict(fault, event="terminal", details={"label": "ai:ready-for-human"}, id="end", ts=2)
    health = dict(schema_version=1, repo=collector.repo, record_type="reader_health", status="ok",
                  history_complete=True, observed_at=3, last_successful_poll_at=3,
                  oldest_retained_at=1, read_failure=None, snapshot_size=1)
    failed = dict(health, status="unreadable", history_complete=False, oldest_retained_at=None,
                  read_failure={"error": "PermissionError"})
    del failed["snapshot_size"]
    # Force stdout ahead of health. The child exits halfway through a
    # replacement, after reporting the preceding failed scan.
    code = """import sys, time
print(sys.argv[1], flush=True)
time.sleep(.1)
for line in sys.argv[2:5]:
    print(line, file=sys.stderr, flush=True)
print(sys.argv[5], flush=True)
"""
    records = [fault, health, failed, dict(health, oldest_retained_at=2, snapshot_size=2), end]
    with subprocess.Popen([sys.executable, "-c", code, *map(json.dumps, records)],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        monitor.drain(collector, child)
    assert collector.history.reader == failed
    assert monitor.attention(collector.history.events) == {"pr-3": ["kill_failed"]}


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
    assert monitor.stage(item, "me", monitor.WORKFLOW) == expected


def test_every_workflow_label_has_one_station_or_planning_meaning():
    # A new pipeline label fails here until someone decides where the page puts it.
    placed = [label for labels in monitor.STATIONS.values() for label in labels]
    assert sorted([*placed, *monitor.PLANNING]) == sorted(pipeline.WORKFLOW_LABELS)


def test_a_renamed_pipeline_label_keeps_its_meaning(monkeypatch):
    # Load the monitor against a pipeline whose labels all have other names.
    # Any label name written into the monitor again loses its meaning here.
    source = Path(pipeline.__file__).read_text()
    source, count = re.subn(r'^(LABEL_\w+ = "ai:)', r"\1new-", source, flags=re.M)
    assert count == len(pipeline.WORKFLOW_LABELS)
    monkeypatch.setattr(sys, "path", list(sys.path))
    renamed_pipeline = load_module("pipeline", pipeline.__file__, source, monkeypatch)
    renamed = load_module("renamed_monitor", monitor.__file__, Path(monitor.__file__).read_text(), monkeypatch)
    names = {label: label.replace("ai:", "ai:new-") for label in pipeline.WORKFLOW_LABELS}
    assert set(names.values()) == renamed_pipeline.WORKFLOW_LABELS

    for kind in ("issue", "pr"):
        for first in names:
            for second in names:
                item = dict(kind=kind, children=0, actor="me", closing=[])
                assert (renamed.stage(dict(item, labels=[names[first], names[second]]), "me")
                        == monitor.stage(dict(item, labels=[first, second]), "me"))
    for label in names:
        for kind, stage in (("terminal", "review"), ("review_handoff", "review"), ("revision_handoff", "fix")):
            event = dict(event=kind, stage=stage, entity="pr", number=3)
            assert (accepts(renamed, dict(event, details={"label": names[label]}))
                    == accepts(monitor, dict(event, details={"label": label})))
        for target in names:
            for stage in ("implement", "review", "fix"):
                event = dict(event="requeued", stage=stage, number=3,
                             entity="issue" if stage == "implement" else "pr")
                assert (accepts(renamed, dict(event, details=dict(from_label=names[label], to_label=names[target])))
                        == accepts(monitor, dict(event, details=dict(from_label=label, to_label=target))))


def test_page_receives_every_label_name_it_uses(server):
    page = request(server)[2].decode()
    state = wait_state(server, lambda s: "labels" in s)
    used = set(re.findall(r"\bdata\.labels\.(\w+)", page))
    assert used and used == set(state["labels"])
    assert not [label for label in pipeline.WORKFLOW_LABELS if label in page]
    assert state["labels"] == dict(
        available=pipeline.LABEL_AVAILABLE, revised=pipeline.LABEL_REVISED,
        hold=pipeline.LABEL_NEEDS_HUMAN, round_limit=pipeline.LABEL_MAX_ITERATIONS,
        planning=["ai:goal", "ai:planned", "ai:proposed"],
        pickup=["ai:available", "ai:changes-requested", "ai:implemented", "ai:revised"])


def test_vocabulary_retries_until_first_success():
    collector = monitor.Collector(threading.Event())
    calls = []

    def read(args):
        calls.append(args)
        if len(calls) == 2:
            assert collector.sources["Vocabulary"]["error"] == "ValueError"
        return "[]" if len(calls) == 1 else '["ai:available"]'

    collector.run = read
    collector.poll("Vocabulary", collector.vocabulary, interval=.1)
    try:
        collector.workers[0].join(timeout=3)
        assert not collector.workers[0].is_alive()
        assert len(calls) == 2 and collector.values["Vocabulary"] == ["ai:available"]
    finally:
        collector.close()


def test_parked_stage_tracks_vocabulary_between_github_reads(tmp_path):
    collector = monitor.Collector(threading.Event())
    collector.repo, collector.root = "example/consumer", tmp_path
    collector.history = monitor.History(collector.repo)
    collector.first_scan.set()
    loop = dict(base_state()["loop"], state="not_running", reason="process_dead",
                record={"scope": {"mode": "full"}})
    collector.values.update(Engines=dict(engines=[], loop_process=loop),
                            Tick=dict(evidence_state="STALE", source_health={"status": "ok"}))
    for name in ("GitHub", "Tick", "Engines", "Records"):
        collector.sources[name] = dict(status="ok", error=None, at=time.time())

    def read(args, **kw):
        if "graphql" in args:
            page = dict(nodes=[], pageInfo=dict(hasNextPage=False))
            return json.dumps(dict(data=dict(repository=dict(p7=dict(closingIssuesReferences=page)))))
        return json.dumps([[dict(number=7, pull_request={}, title="PR", labels=[dict(name="ai:other")]),
                            dict(number=8, title="Held", labels=[dict(name=monitor.HOLD)])]])

    collector.run = read
    collector.values["GitHub"] = monitor.github(collector)
    for status in ("loading", "failed", "ok", "cached", "recognized"):
        if status != "loading":
            collector.values["Vocabulary"] = list(monitor.WORKFLOW)
            if status == "recognized":
                collector.values["Vocabulary"].append("ai:other")
        collector.sources["Vocabulary"] = dict(
            status="ok" if status in ("cached", "recognized") else status,
            error="TimeoutExpired" if status == "failed" else None,
            at=time.time() - (3600 if status == "cached" else 0))
        state = collector.state()
        item = state["items"]["pr-7"]
        assert item["labels"] == ["ai:other"]
        assert state["items"]["issue-8"]["stage"] == "Needs decision"
        assert state["alarms"] == ([dict(source="Vocabulary", text="Vocabulary read failed")]
                                   if status == "failed" else [])
        if status in ("ok", "cached"):
            assert item["stage"] == "Parked" and state["counts"]["turn"] == 2
            assert state["counts"]["tasks"] == 2 and state["counts"]["queued"] == 0
            assert state["schedule"]["waiting"] == 0
        else:
            assert item["stage"] == "Unknown"
            assert all(state["counts"][key] is None for key in ("turn", "tasks", "queued"))
            assert state["schedule"]["waiting"] is None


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


def test_operator_source_failure_repeats_and_recovers_without_losing_github(monkeypatch, tmp_path):
    monkeypatch.delenv("PIPELINE_TRUSTED_AUTHOR", raising=False)
    collector = monitor.Collector(threading.Event())
    collector.repo, collector.root = "example/consumer", tmp_path
    collector.history = monitor.History(collector.repo)
    collector.first_scan.set()
    collector.values["Engines"] = dict(engines=[], loop_process=base_state()["loop"])
    collector.values["Tick"] = base_state()["tick"]
    for name in ("Engines", "Tick", "Records", "Vocabulary"):
        collector.sources[name] = dict(status="ok", error=None, at=time.time())

    def read(args, **kw):
        if "config" in args:
            if login is None:
                raise subprocess.TimeoutExpired(args, kw["timeout"])
            return json.dumps(dict(schema_version=1, target=dict(repo=collector.repo),
                                   context=dict(kind="standalone_default_invocation"),
                                   config=dict(operator_login=login)))
        if "graphql" in args:
            actor = dict(actor=dict(login="alice"), label=dict(name="ai:available"))
            page = dict(nodes=[], pageInfo=dict(hasNextPage=False))
            issue = dict(closedByPullRequestsReferences=page, timelineItems=dict(page, nodes=[actor]))
            return json.dumps(dict(data=dict(repository=dict(i7=issue))))
        return '[[{"number":7,"title":"Fix","labels":[{"name":"ai:available"}],"sub_issues_summary":{"total":0}}]]'

    collector.run = read
    alarm = dict(source="Operator configuration", text="Operator configuration read failed")
    for login, override in [(None, ""), (None, ""), ("alice", ""), (None, ""), ("", ""), (None, " alice ")]:
        if override:
            monkeypatch.setenv("PIPELINE_TRUSTED_AUTHOR", override)
        collector.stop.clear()
        collector.poll("GitHub", lambda: monitor.github(collector), 60)
        until(lambda: collector.sources["GitHub"]["status"] != "loading")
        collector.close()
        state = collector.state()
        failed = login is None and not override
        assert state["alarms"] == ([alarm] if failed else [])
        assert state["sources"]["GitHub"]["status"] == "ok" and not state["relationship_errors"]
        assert state["items"]["issue-7"]["actor"] == "alice"
        if failed:
            assert state["sources"][alarm["source"]]["error"] == "TimeoutExpired"
            assert alarm["source"] in state["unavailable"]
        else:
            assert state["sources"][alarm["source"]]["status"] == "ok"
        if login or override:
            assert state["items"]["issue-7"]["stage"] == "Queued" and state["counts"]["queued"] == 1
        else:
            assert state["items"]["issue-7"]["stage"] == "Unknown"
            assert all(state["counts"][key] is None for key in ("alarms", "turn", "tasks", "queued"))


def test_slow_github_pages_cannot_refresh_old_pickup_labels(monkeypatch, tmp_path):
    collector = monitor.Collector(threading.Event())
    collector.repo, collector.root = "example/consumer", tmp_path
    collector.history = monitor.History(collector.repo)
    collector.first_scan.set()
    now = 1000
    monkeypatch.setattr(monitor, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
    pages = []

    def read(args, **kw):
        nonlocal now
        if "graphql" not in args:
            return '[[{"number":7,"pull_request":{},"title":"Fix","labels":[{"name":"ai:revised"}]}]]'
        pages.append((args[-1], kw["timeout"]))
        now += 19
        more = len(pages) < 10
        if not more:
            collector.stop.set()
        info = dict(hasNextPage=more, endCursor=str(len(pages)))
        link = dict(number=2, state="OPEN", repository={"nameWithOwner": collector.repo})
        return json.dumps(dict(data=dict(repository=dict(
            p7={"closingIssuesReferences": dict(nodes=[link], pageInfo=info)}))))

    collector.run = read
    collector.poll("GitHub", lambda: monitor.github(collector), 60)
    until(lambda: collector.sources["GitHub"]["status"] != "loading")
    collector.close()
    assert 'after:"1"' in pages[1][0]
    assert pages[-1][1] == 9
    loop = dict(base_state()["loop"], state="not_running", reason="process_dead",
                record={"scope": {"mode": "full", "targets": []}})
    collector.values.update(Engines=dict(engines=[], loop_process=loop),
                            Tick=dict(evidence_state="STALE", source_health={"status": "ok"}))
    for name in ("Engines", "Tick", "Records", "Vocabulary"):
        collector.sources[name] = dict(status="ok", error=None, at=now)
    state = collector.state()
    assert state["sources"]["GitHub"]["at"] == 1000
    assert state["sources"]["GitHub"]["stale"]
    assert state["items"]["pr-7"]["issues"] is None
    assert state["counts"]["tasks"] is state["counts"]["queued"] is None
    assert state["schedule"]["level"] == "unknown" and state["schedule"]["waiting"] is None
    assert not any("Loop ended" in alarm["text"] for alarm in state["alarms"])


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
    assert monitor.condition(dict(engine("launching"), marker_mtime=1, observed_at=3),
                             dict(last_completed_tick_at=2), {})["level"] == "alarm"


def test_stall_alarm_identifies_the_dispatch_separately_from_elapsed_time():
    for minutes in (31, 32):
        state = base_state()
        state["engines"] = [dict(engine("live"), name="pr-7", dispatch_id="run",
                                 label=f"STALLED-{minutes}m")]
        monitor.project(state, {"items": {}})
        assert state["alarms"] == [dict(key="pr-7", kind="stalled", dispatch_id="run",
                                        text=f"Stalled {minutes} min")]


@pytest.mark.parametrize("kind,stage,details", [
    ("launch", "review", {}),
    ("review_handoff", "review", {"label": "ai:changes-requested"}),
    ("review_handoff", "review", {"label": "ai:implemented", "outcome": "discard"}),
    ("revision_handoff", "fix", {"label": "ai:revised"}),
    ("terminal", "", {"label": "ai:needs-human-decision"}),
    ("pr_handoff", "implement", {"issue_number": 3, "pr_number": 7, "created": False}),
    ("requeued", "review", {"from_label": "ai:reviewing", "to_label": "ai:revised"}),
    ("held_result_published", "fix", {"outcome": "recheck"}),
])
def test_attention_is_item_specific_and_reopens(kind, stage, details):
    stream = monitor.History("example/consumer")
    entity = "issue" if stage == "implement" else "pr"
    fault = attention_event(entity, stage)
    end = dict(fault, event=kind, id="end", ts=2, details=details)
    stream.line(json.dumps(fault))
    other = dict(end, id="other", number=4)
    if kind == "pr_handoff":
        other["details"] = dict(details, issue_number=4)
    stream.line(json.dumps(other))
    assert f"{entity}-3" in monitor.attention(stream.events)
    stream.line(json.dumps(end))
    assert not stream.incomplete and monitor.attention(stream.events) == {}
    stream.line(json.dumps(dict(fault, id="next", ts=3)))
    assert f"{entity}-3" in monitor.attention(stream.events)


@pytest.mark.parametrize("kind,stage,details", [
    ("terminal", "review", {}),
    ("terminal", "review", {"label": "ai:reviewing"}),
    ("terminal", "review", {"label": []}),
    ("review_handoff", "review", {"label": " "}),
    ("review_handoff", "fix", {"label": "ai:changes-requested"}),
    ("revision_handoff", "fix", {}),
    ("revision_handoff", "fix", {"label": "ai:implemented"}),
    ("pr_handoff", "implement", {"issue_number": 3, "pr_number": 7, "created": 1}),
    ("launch", "implement", {}),
    ("requeued", "review", {}),
    ("held_result_published", "review", {}),
])
def test_malformed_recovery_keeps_attention_and_marks_history_incomplete(kind, stage, details):
    stream = monitor.History("example/consumer")
    entity = "issue" if kind == "pr_handoff" else "pr"
    fault = attention_event(entity, "implement" if entity == "issue" else "review")
    stream.line(json.dumps(fault))
    stream.line(json.dumps(dict(fault, event=kind, id="bad", ts=2, stage=stage, details=details)))
    assert monitor.attention(stream.events) == {f"{entity}-3": ["kill_failed"]}
    assert stream.incomplete and len(stream.events) == 1


def test_duplicate_transition_label_cannot_confirm_recovery():
    stream = monitor.History("example/consumer")
    fault = attention_event("pr", "review")
    stream.line(json.dumps(fault))
    end = dict(fault, event="terminal", id="end", ts=2, details={"label": "ai:ready-for-human"})
    stream.line(json.dumps(end).replace('"label":', '"label": null, "label":'))
    assert stream.incomplete and monitor.attention(stream.events) == {"pr-3": ["kill_failed"]}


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
        assert state["alarms"] == [{"source": "Engines", "text": "Engines read failed"}]


@pytest.mark.parametrize("name", ["GitHub", "Tick", "Engines", "Vocabulary", "Events", "Records"])
def test_required_source_failure_is_observed_even_when_alarm_total_is_unknown(name):
    state = base_state()
    state["sources"][name] = dict(status="loading", error=None)
    if name == "Engines":
        state["loop"] = state["engines"] = None
    if name == "Tick":
        state["tick"] = None
    current = None if name == "GitHub" else {"items": {}}
    for status in ("loading", "replaying", "failed", "failed", "ok"):
        failed = status == "failed"
        state["sources"][name].update(status=status, error="TimeoutExpired" if failed else None)
        monitor.project(state, current)
        if status != "ok":
            assert name in state["unavailable"] and state["counts"]["alarms"] is None
        expected = [dict(source=name, text=f"{name} read failed")] if failed else []
        assert state["alarms"] == expected


@pytest.mark.parametrize("status,reason", [
    ("unavailable", "record_unreadable"), ("unavailable", "record_malformed"),
    ("unavailable", "classifier_unavailable"), ("unknown", "identity_unreadable"),
    ("unknown", "process_state_unreadable"),
])
def test_failed_loop_observation_has_its_own_alarm(status, reason):
    state = base_state()
    state["loop"].update(state=status, reason=reason)
    if status == "unknown":
        state["loop"]["source_health"]["process"] = "unreadable"
    monitor.project(state, {"items": {}})
    assert "Loop process" in state["unavailable"]
    assert state["alarms"] == [dict(source="Loop process", text="Loop process read failed")]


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
    def read(helper):
        if "engine-progress" in helper.args:
            return json.dumps(dict(schema_version=1, observed_at=time.time(), engines=[],
                                   loop_process=base_state()["loop"],
                                   source_health={"status": "unreadable", "error": "PermissionError"}))
        return '{"schema_version":1,"observed_at":1,"source_health":{"status":"ok"}}'

    monkeypatch.setattr(monitor.SnapshotReader, "request", read)
    collector = monitor.Collector(threading.Event())
    collector.start()
    try:
        until(lambda: all(collector.state()["sources"][key]["error"] for key in ("Engines", "Tick")))
        state = collector.state()
        assert state["loop"]["state"] == "running"
        assert state["engines"] is None
        assert state["tick"] is None
        assert {a.get("source") for a in state["alarms"]} >= {"Engines", "Tick"}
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


@pytest.mark.parametrize("issues,current", [([], True), ([4], True), ([2], True), ([2], False)])
def test_handoff_cannot_supply_or_change_current_closing_issues(issues, current):
    state = base_state()
    pr = dict(stage="Ready for you", kind="pr", issues=issues, labels=["ai:ready-for-human"])
    state["items"] = {"pr-7": pr}
    state["events"] = [dict(event="pr_handoff", entity="issue", number=2,
                            details={"issue_number": 2, "pr_number": 7, "created": True})]
    monitor.project(state, {"items": state["items"]} if current else None)
    item = state["items"]["pr-7"]
    assert item["issues"] == (issues if current else None)
    assert item["handoffs"] == [2]
    assert "handoffs" not in pr and pr["issues"] == issues


def test_stale_issue_does_not_claim_a_current_closing_pr_or_label_actor():
    state = base_state()
    issue = dict(kind="issue", stage="Conflicting labels", actor="alice", children=0,
                 closing=[("a/b", 7)], labels=["ai:available"])
    state["items"] = {"issue-2": issue}
    state["sources"]["GitHub"]["stale"] = True
    monitor.project(state, None)
    last = state["items"]["issue-2"]
    assert last["stage"] == "Conflicting labels"
    assert last["closing"] is last["actor"] is None
    assert issue["closing"] == [("a/b", 7)] and issue["actor"] == "alice"
    assert not state["alarms"] and state["counts"]["alarms"] is None


def test_failed_issue_link_read_keeps_rest_evidence(target, monkeypatch):
    shim = target.parent / "gh"
    shim.write_text("""#!/bin/sh
if [ "$2" = graphql ]; then echo 'rate limit' >&2; exit 1; fi
echo '[[{"number":9,"title":"needs help","labels":[{"name":"ai:needs-human-decision"}]},
        {"number":8,"title":"PR","pull_request":{},"labels":[{"name":"ai:implemented"}]},
        {"number":7,"title":"candidate","sub_issues_summary":{"total":0},"labels":[{"name":"ai:available"}]}]]'
""")
    collector = monitor.Collector(threading.Event())
    collector.start()
    try:
        until(lambda: collector.state()["sources"]["GitHub"]["status"] != "loading")
        state = collector.state()
        assert state["items"]["issue-9"]["stage"] == "Needs decision"
        assert state["items"]["pr-8"]["issues"] is None
        assert state["items"]["issue-7"]["stage"] == "Unknown"
        assert state["counts"]["queued"] is None and state["counts"]["alarms"] is None
        assert {"source": "GitHub relationships", "text": "GitHub relationships read failed"} in state["alarms"]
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
    request = monitor.SnapshotReader.request

    def slow(helper):
        if "engine-progress" in helper.args:
            began.wait(2)
            time.sleep(.15)
        return request(helper)

    def read(args, **kw):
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

    monkeypatch.setattr(monitor.SnapshotReader, "request", slow)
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


@pytest.mark.parametrize("damaged", ["tick-001.jsonl", "tick-002.jsonl", "tick-003.jsonl"])
def test_scheduling_uses_only_independently_readable_tick_evidence(tmp_path, damaged):
    logs = tmp_path / ".tick-log"
    logs.mkdir()
    summary = dict(ts=300, pr=None, phase="summary", stage="", action="tick_complete", reason="",
                   details=dict(tick_state={"status": "ok"},
                                cadence=dict(next_wake_seconds=270, stop=False, reason="wait")))
    (logs / "tick-002.jsonl").write_text(json.dumps(summary) + "\n")
    with (logs / damaged).open("a") as log:
        log.write("{bad}\n")
    state = base_state()
    tick = state["tick"] = read_tick(tmp_path)
    assert tick["source_health"]["status"] == "degraded" and tick["evidence_state"] == "STALE"
    state["sources"]["Tick"]["status"] = "degraded"
    state["loop"].update(state="not_running", reason="process_dead", record={"scope": {"mode": "full"}})
    state["items"] = {"pr-7": dict(kind="pr", stage="Awaiting review", labels=["ai:implemented"])}
    state["events"] = [dict(event="crash", ts=100, entity="pipeline", number=None)]
    monitor.project(state, {"items": state["items"]})
    assert "Tick" in state["unavailable"] and state["counts"]["alarms"] is None
    assert state["outcome"]["level"] == "unknown"
    if damaged < tick["source_log"]:
        assert state["schedule"]["level"] == "alarm" and state["schedule"]["waiting"] == 1
        assert {"kind": "unclean_stop", "text": "Loop ended without cleanup"} in state["alarms"]
    else:
        assert state["schedule"]["level"] == "unknown"
        assert not state["alarms"]


def test_tick_refresh_cannot_turn_an_earlier_launch_scan_into_an_alarm():
    lease = dict(engine("launching"), name="pr-7", marker_mtime=100, observed_at=102)

    def refresh(row, completion):
        state = base_state()
        state["tick"]["last_completed_tick_at"] = completion
        state["engines"] = [row]
        return monitor.project(state, {"items": {}})

    assert refresh(lease, 99)["engines"][0]["condition"]["level"] == "normal"
    # TickLog truncates completion timestamps to seconds. Even a scan at
    # 104.9 may precede a completion logged at 104.
    for observed in (102, 104, 104.9, None, "invalid"):
        state = refresh(dict(lease, observed_at=observed), 104)
        assert state["engines"][0]["condition"]["level"] == "unknown"
        assert not state["alarms"] and state["counts"]["alarms"] is None

    live = dict(engine("live"), name="pr-7", observed_at=105, label="-", progress_source="none")
    assert refresh(live, 104)["counts"]["alarms"] == 0
    stuck = refresh(dict(lease, observed_at=105), 104)
    assert stuck["counts"]["alarms"] == 1
    assert stuck["alarms"][0]["key"] == "pr-7"


@pytest.mark.parametrize("damaged, mtime, expected", [
    ("tick-001.jsonl", 200, "alarm"),
    ("tick-002.jsonl", 200, "unknown"),
    ("tick-004.jsonl", 200, "alarm"),
    ("tick-001.jsonl", 300, "unknown"),
    ("tick-001.jsonl", None, "unknown"),
])
def test_launch_age_uses_the_completion_log_independently_of_schedule(tmp_path, damaged, mtime, expected):
    logs = tmp_path / ".tick-log"
    logs.mkdir()
    summary = dict(ts=300, pr=None, phase="summary", stage="", action="tick_complete", reason="",
                   details=dict(tick_state={"status": "ok"}))
    (logs / "tick-002.jsonl").write_text(json.dumps(summary) + "\n")
    (logs / "tick-003.jsonl").write_text(json.dumps(dict(summary, action="startup_context", ts=310)) + "\n")
    with (logs / damaged).open("a") as log:
        log.write("{bad}\n")
    state = base_state()
    tick = state["tick"] = read_tick(tmp_path)
    assert tick["source_health"]["status"] == "degraded"
    assert tick["source_log"] == "tick-003.jsonl" and tick["completion_source_log"] == "tick-002.jsonl"
    state["sources"]["Tick"]["status"] = "degraded"
    state["engines"] = [dict(engine("launching"), name="pr-7", marker_mtime=mtime, observed_at=311)]
    monitor.project(state, {"items": {}})
    assert state["engines"][0]["condition"]["level"] == expected
    alarm = dict(key="pr-7", kind="launching", dispatch_id=None, text="Launching")
    assert (alarm in state["alarms"]) == (expected == "alarm")
    assert state["outcome"]["level"] == "unknown" and state["counts"]["alarms"] is None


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


def malformed_engine_reply(reply):
    data = json.loads(reply)
    data["engines"][0]["source_health"] = "ok"
    return json.dumps(data)


def select_install(path):
    record = dict(id="pr-pipeline@pr-pipeline", enabled=True, installPath=str(path))
    inventory = path.parent / "inventory"
    inventory.write_text(json.dumps([dict(record, enabled=False, installPath="/disabled"), record]))


def tree_state(*roots):
    return {p: p.stat().st_mtime_ns for root in roots for p in root.rglob("*")}


def read_tick(root):
    helper = monitor.SnapshotReader(threading.Event(), [monitor.LIB / "pipeline.py", "dispatch-scope",
                                    "--log-dir", root / ".tick-log"], monitor.tick_snapshot)
    try:
        return helper.read()
    finally:
        helper.close()


def live_marker(root):
    path = root / "pr-7"
    path.mkdir(parents=True)
    pid = os.getpid()
    (path / "dispatch.json").write_text(json.dumps(dict(
        stage="review", engine="codex", pr_number=7, base_ref="main", base_sha="b", head_sha="h",
        pre_label="ai:implemented", dispatch_id="review-7", deadline=time.time() + 600,
        pid=pid, pgid=os.getpgid(pid), start_time=process_control.get_process_start_time(pid))))
    (path / "heartbeat").touch()


def load_module(name, path, source, monkeypatch):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    exec(compile(source, path, "exec"), module.__dict__)
    return module


def accepts(module, event):
    try:
        module.validate_recovery(event)
        return True
    except ValueError:
        return False


def attention_event(entity, stage):
    return dict(schema_version=1, repo="example/consumer", event="attention", entity=entity,
                stage=stage, number=3, id="alarm", ts=1, message="attention",
                details={"reason": "kill_failed", "source_action": "kill_failed"})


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
    end, state = time.monotonic() + 30, None
    while time.monotonic() < end:
        # A page that restarts keeps its socket and answers only when it is back.
        with contextlib.suppress(TimeoutError):
            state = json.loads(request(port, "/api/state")[2])
            if ready(state):
                return state
        time.sleep(0.05)
    pytest.fail(str(state))


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as probe:
        return probe.getsockname()[1]


def listening(port):
    # Connect without a request, so the check does not count as a page view.
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except ConnectionRefusedError:
        return False


def request(port, path="/", method="GET", **headers):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        client.request(method, path, headers=headers)
        response = client.getresponse()
        return response.status, response.headers, response.read()
    finally:
        client.close()


def fail_symlink_check(monkeypatch, path):
    """Make every symlink check of ``path`` fail.

    ``Path.is_symlink()`` reports False, as Python 3.14 does for any OS error.
    ``os.lstat()`` raises the error. The test then proves the same outcome on
    every supported version. ``Path.lstat()`` still works, so a lookup that
    comes before a guard cannot raise the error in place of that guard.
    """
    real_is_symlink, real_lstat = Path.is_symlink, os.lstat

    def lstat(candidate, **kwargs):
        if candidate in (path, str(path)):
            raise OSError(errno.EIO, "lstat failed")
        return real_lstat(candidate, **kwargs)

    monkeypatch.setattr(Path, "is_symlink", lambda self: self != path and real_is_symlink(self))
    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(Path, "lstat", lambda self: os.stat(self, follow_symlinks=False))
