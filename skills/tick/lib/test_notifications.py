"""Public notification path with a real, independent HTTP receiver."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from test_smoke_loop import make_loop_repo, run_until_reported_stop

LAUNCHER = Path(__file__).resolve().parents[1] / "pr-pipeline.sh"


@pytest.fixture
def checkout(tmp_path):
    repo, env = make_loop_repo(tmp_path)
    env.update(PR_PIPELINE_HOME=str(LAUNCHER.parents[2]), PR_PIPELINE_PYTHON=sys.executable,
               LOOP_TEST_STAGE="fix")
    (repo / "label").write_text("ai:max-iterations")
    return repo, env


@pytest.fixture
def receiver():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            self.server.headers_seen.append(self.headers)
            self.server.receipts.append((self.path, data))
            self.server.arrived.set()
            self.server.release.wait(timeout=12)
            self.send_response(self.server.code)
            if self.server.code == 302:
                self.send_header("Location", "/redirect")
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.url = f"http://127.0.0.1:{server.server_port}/private-key"
        server.arrived = threading.Event()
        server.release = threading.Event()
        server.release.set()
        server.receipts = []
        server.headers_seen = []
        server.code = 204
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def stalled_resolver(checkout, tmp_path):
    # Stall resolution in the real HTTP child, before it can connect. A socket
    # timeout cannot bound resolution. Keep the launcher and delivery code intact.
    install = tmp_path / "install"
    shutil.copytree(LAUNCHER.parents[1], install / "skills", ignore=shutil.ignore_patterns("__pycache__"))
    checkout[1]["PR_PIPELINE_HOME"] = str(install)
    script = install / "skills/tick/lib/notifications.py"
    script.rename(script.with_suffix(".source"))
    script.write_text("""
import socket, sys, time
from pathlib import Path

if sys.argv[1:] == ["_post"]:
    def stall(*args, **kwargs):
        Path("resolving").touch()
        time.sleep(20)
        raise OSError
    socket.getaddrinfo = stall

exec(compile(Path(__file__).with_suffix(".source").read_text(), __file__, "exec"))
""")
    return script


def test_detached_loop_reaches_receiver_after_chat_exits(checkout, receiver):
    repo, env = checkout
    notify(checkout, "enable", "--webhook", input=receiver.url)
    result = run_until_reported_stop(repo, env, ["--loop", "pr:7"])
    assert "stop=true" in result and "private-key" not in result
    (path, data), = receiver.receipts
    assert path == "/private-key"
    message = json.loads(data)
    assert message["event"] == "stopped" and message["repo"] == "example/loop"
    assert message["id"] and "PR #7" in message["message"]
    assert "private-key" not in notify(checkout).stdout


def test_replay_only_milestones_no_private_text_or_duplicate_delivery(checkout, receiver):
    append(checkout, "launch", number=500)
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "tick_complete")
    append(checkout, "launch", number=225, stage="implement", model="private-key")
    append(checkout, "launch", number=226, stage="review")
    append(checkout, "engine_stalled", number=226, progress_age_seconds=64)
    append(checkout, "kill_failed", number=226)
    append(checkout, "kill_failed", number=226)
    append(checkout, "notify_terminal_label", number=226, entity="pr", label="ai:max-iterations",
           rounds=5, max_iterations=5)
    append(checkout, "loop_target_stop", reason="target issue #225: pr #226 ai:max-iterations; private-key")
    append(checkout, "startup_target_invalid")
    append(checkout, "tick_crash")
    for _ in range(2):
        notify(checkout, "retry")
    received = [json.loads(data) for _, data in receiver.receipts]
    assert [row["event"] for row in received] == [
        "launch", "launch", "stalled", "attention", "terminal", "stopped", "startup_failure", "crash"]
    assert len({row["id"] for row in received}) == len(received)
    assert "private-key" not in str(received) and "500 " not in str(received)
    assert "issue #225" in received[0]["message"]
    assert "reviewer" in received[1]["message"]
    assert "64s" in received[2]["message"]
    terminal = received[4]
    assert "PR #226" in terminal["message"] and "review limit" in terminal["message"]
    assert "5/5" in terminal["message"]
    assert terminal["url"] == "https://github.com/example/loop/pull/226"
    assert "issue #225" in received[5]["message"]


def test_local_inbox_without_network_or_chat(checkout, receiver):
    notify(checkout, "enable")
    append(checkout, "launch", number=9, stage="fix")
    append(checkout, "notify_terminal_label", number=9, entity="pr", label="ai:ready-for-human")
    result = run_until_reported_stop(*checkout, ["--loop", "pr:7"])
    assert "stop=true" in result
    inbox = notify(checkout).stdout
    assert "local" in inbox and "PR #9" in inbox and "fixer" in inbox
    assert "ready for human review" in inbox
    assert not receiver.receipts


def test_failed_send_survives_restart_and_log_pruning(checkout, receiver):
    notify(checkout, "enable", "--webhook", input=receiver.url)
    receiver.code = 503
    append(checkout, "notify_terminal_label", number=9, entity="pr", label="ai:needs-human-decision")
    failed = notify(checkout, "retry", code=1)
    assert "private-key" not in failed.stdout + failed.stderr
    assert "1 pending" in notify(checkout).stdout
    log_path(checkout).unlink()
    receiver.code = 204
    notify(checkout, "retry")
    notify(checkout, "retry")
    assert len(receiver.receipts) == 2 and receiver.receipts[0] == receiver.receipts[1]
    assert "0 pending" in notify(checkout).stdout


@pytest.mark.parametrize("partial", [False, True], ids=["empty", "partial"])
def test_retry_resumes_returning_log_without_sending_pre_enable_history(checkout, receiver, partial):
    log = log_path(checkout)
    append(checkout, "launch", number=500)
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "launch", number=501)
    receiver.code = 503
    notify(checkout, "retry", code=1)

    hidden = log.rename(log.with_suffix(".away"))
    if partial:
        append(checkout, "launch", number=502)
    receiver.code = 204
    notify(checkout, "retry")
    assert "0 pending" in notify(checkout).stdout
    assert receiver.receipts[0] == receiver.receipts[1]
    if partial:
        assert "PR #502" in json.loads(receiver.receipts[2][1])["message"]
        log.rename(log.with_name("tick-002.jsonl"))

    hidden.rename(log)
    append(checkout, "launch", number=503)
    notify(checkout, "retry")
    notify(checkout, "retry")
    numbers = [501, 501, 502, 503] if partial else [501, 501, 503]
    assert [json.loads(data)["message"] for _, data in receiver.receipts] == [
        f"PR #{number} reviewer started" for number in numbers]


@pytest.mark.parametrize("watch", [False, True], ids=["retry", "observer"])
@pytest.mark.parametrize("rewrite", [False, True], ids=["truncate", "rewrite"])
def test_suffix_change_does_not_export_pre_enable_milestones(checkout, receiver, watch, rewrite):
    append(checkout, "launch", number=500)
    log = log_path(checkout)
    boundary = log.stat().st_size
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "launch", number=501)

    def change_suffix():
        with log.open("r+b") as stream:
            if rewrite:
                stream.seek(boundary)
                suffix = stream.read()
                stream.seek(boundary)
                stream.write(suffix.replace(b"501", b"502"))
            else:
                stream.truncate(boundary)

    if watch:
        with subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).with_name("notifications.py")),
                               "_watch"], cwd=checkout[0], env=checkout[1], stdin=subprocess.PIPE) as proc:
            try:
                assert receiver.arrived.wait(10)
                change_suffix()
            finally:
                proc.stdin.close()  # Final scan uses the same in-memory reader.
            assert proc.wait(timeout=10) == 0
    else:
        notify(checkout, "retry")
        change_suffix()
        notify(checkout, "retry")

    notify(checkout, "retry")
    numbers = [501, 502] if rewrite else [501]
    assert [json.loads(data)["message"] for _, data in receiver.receipts] == [
        f"PR #{number} reviewer started" for number in numbers]
    database, = (Path(checkout[1]["HOME"]) / "notifications").glob("*/inbox.sqlite")
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT id, state FROM alerts ORDER BY rowid").fetchall() == [
            (headers["Idempotency-Key"], "accepted") for headers in receiver.headers_seen]


def test_rewrite_cannot_expose_an_attention_duplicate_skipped_at_enable(checkout, receiver):
    append(checkout, "kill_failed", number=500)
    append(checkout, "kill_failed", number=500)
    notify(checkout, "enable", "--webhook", input=receiver.url)
    log = log_path(checkout)
    original = log.read_bytes()
    # The second record is no longer a duplicate, but it predates opt-in.
    log.write_bytes(original.replace(b"500", b"501", 1))
    notify(checkout, "retry")
    log.write_bytes(original)
    notify(checkout, "retry")
    (_, data), = receiver.receipts
    assert "PR #501" in json.loads(data)["message"]


def test_live_observer_retires_replacement_without_replaying_it_on_restart(checkout, receiver):
    log = log_path(checkout)
    append(checkout, "launch", number=500)
    notify(checkout, "enable", "--webhook", input=receiver.url)
    database, = (Path(checkout[1]["HOME"]) / "notifications").glob("*/inbox.sqlite")
    append(checkout, "launch", number=501)
    with subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).with_name("notifications.py")),
                           "_watch"], cwd=checkout[0], env=checkout[1], stdin=subprocess.PIPE) as proc:
        try:
            assert receiver.arrived.wait(10)
            receiver.arrived.clear()
            hidden = log.rename(log.with_suffix(".away"))
            append(checkout, "launch", number=502)
            assert receiver.arrived.wait(10)
            # Wait for the observer to commit the acknowledgement before removal.
            wait_for_lock(database.parent / "delivery.lock", timeout=5)
            replacement = log.rename(log.with_suffix(".later"))
            hidden.replace(log)
            append(checkout, "launch", number=503)
        finally:
            proc.stdin.close()  # The same observer performs the final scan.
        assert proc.wait(timeout=10) == 0
    assert [json.loads(data)["message"] for _, data in receiver.receipts] == [
        f"PR #{number} reviewer started" for number in (501, 502, 503)]
    with closing(sqlite3.connect(database)) as db:
        saved = json.loads(db.execute("SELECT cursor FROM subscription").fetchone()[0])
        position, = saved["files"]
        assert position["ino"] == log.stat().st_ino and position["offset"] == log.stat().st_size
        accepted = db.execute("SELECT id, state FROM alerts ORDER BY rowid").fetchall()
        assert accepted == [(headers["Idempotency-Key"], "accepted") for headers in receiver.headers_seen]

        # A fresh reader has no cursor for the displaced post-enable file.
        replacement.replace(log)
        notify(checkout, "retry")
        assert db.execute("SELECT id, state FROM alerts ORDER BY rowid").fetchall() == accepted
        assert len(receiver.receipts) == 3


def test_retired_log_rewritten_at_same_offset_still_delivers_new_outcome(checkout, receiver):
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "notify_terminal_label", number=226, entity="pr", label="ai:ready-for-human")
    notify(checkout, "retry")
    log = log_path(checkout)
    hidden = log.rename(log.with_suffix(".away"))
    notify(checkout, "retry")

    # Same inode, offset, timestamp, item and kind, but a different decision.
    hidden.write_text(hidden.read_text().replace("ai:ready-for-human", "ai:max-iterations"))
    hidden.rename(log)
    notify(checkout, "retry")
    assert [json.loads(data)["message"] for _, data in receiver.receipts] == [
        "PR #226 ready for human review", "PR #226 reached the review limit"]


def test_upgrade_preserves_post_enable_position_with_legacy_alert_id(checkout, receiver):
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "launch", number=502)
    notify(checkout, "retry")
    log = log_path(checkout)
    database, = (Path(checkout[1]["HOME"]) / "notifications").glob("*/inbox.sqlite")
    with closing(sqlite3.connect(database)) as db:
        # Recreate an older subscription with a generation-based accepted ID.
        original = json.loads(db.execute("SELECT cursor FROM subscription").fetchone()[0])
        position, = original["files"]
        assert position["at_enable"] is False
        state = {key: original[key] for key in ("version", "repo", "files")}
        state["checksum"] = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
        record = f'{position["dev"]}:{position["ino"]}:{position["generation"]}:0'
        identity = [state["repo"], record, 1797474490, "launch", "pr", 502]
        payload = json.loads(receiver.receipts[0][1])
        payload["id"] = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        with db:
            db.execute("UPDATE alerts SET id=?, payload=?", (payload["id"], json.dumps(payload)))
            db.execute("UPDATE subscription SET cursor=?", (json.dumps(state),))

        hidden = log.rename(log.with_suffix(".away"))
        notify(checkout, "retry")
        hidden.rename(log)
        append(checkout, "launch", number=503)
        notify(checkout, "retry")
        assert db.execute("SELECT state FROM alerts WHERE id=?", (payload["id"],)).fetchone() == ("accepted",)
    assert [json.loads(data)["message"] for _, data in receiver.receipts] == [
        "PR #502 reviewer started", "PR #503 reviewer started"]


@pytest.mark.parametrize("endpoint", [
    "https://user:private-key@example.invalid/topic", "http://example.invalid/private-key",
    "file:///private-key", "http://127.0.0.1.evil/private-key", "https://example.invalid:bad/private-key",
    "https://example.invalid/#private-key", "https://example.invalid/private-key\r\nInjected: yes",
])
def test_bad_destination_never_enables_or_echoes_secrets(checkout, endpoint):
    failure = notify(checkout, "enable", "--webhook", input=endpoint, code=1)
    assert "private-key" not in failure.stderr + failure.stdout
    assert "disabled" in notify(checkout).stdout


def test_explicit_push_test_and_disable_do_not_replay_disabled_events(checkout, receiver):
    notify(checkout, "enable", "--ntfy", input=receiver.url)
    result = notify(checkout, "test")
    assert "accepted" in result.stdout
    assert "private-key" not in result.stdout + result.stderr
    assert "test" in receiver.receipts[0][1].decode().lower()
    assert receiver.headers_seen[0]["Click"] == "https://github.com/example/loop"
    assert receiver.headers_seen[0]["Title"] == "PR pipeline - example/loop"
    notify(checkout, "disable")
    assert "disabled" in notify(checkout).stdout
    run_until_reported_stop(*checkout, ["--loop", "pr:7"])
    assert len(receiver.receipts) == 1
    notify(checkout, "enable", "--ntfy", input=receiver.url)
    append(checkout, "notify_terminal_label", number=226, entity="pr", label="ai:max-iterations")
    notify(checkout, "retry")
    assert len(receiver.receipts) == 2
    assert receiver.headers_seen[1]["Click"].endswith("/pull/226")
    assert b"PR #226" in receiver.receipts[1][1]


def test_local_config_permissions_checkout_isolation_and_redirect(checkout, receiver):
    repo, env = checkout
    env["PR_PIPELINE_CONFIG"] = str(repo / "operator.toml")
    notify(checkout, "enable", "--webhook", input=receiver.url, code=1)
    assert not (repo / "notifications").exists()
    env["PR_PIPELINE_CONFIG"] = str(Path(env["HOME"]) / "operator.toml")
    notify(checkout, "enable", "--webhook", input=receiver.url)
    database, = (Path(env["HOME"]) / "notifications").glob("*/inbox.sqlite")
    assert database.stat().st_mode & 0o077 == 0
    database.chmod(0o644)
    notify(checkout, "test", code=1)
    assert not receiver.receipts
    database.chmod(0o600)
    receiver.code = 302
    fail = notify(checkout, "test", code=1)
    assert "private-key" not in fail.stdout + fail.stderr
    assert len(receiver.receipts) == 1
    subprocess.run(["git", "remote", "set-url", "origin", "https://github.com/example/other.git"],
                   cwd=repo, check=True)
    env["PIPELINE_REPO"] = "example/other"
    notify(checkout, "test", code=1)
    assert len(receiver.receipts) == 1


def test_pending_cannot_be_redirected_by_reconfiguration(checkout, receiver):
    notify(checkout, "enable", "--webhook", input=receiver.url)
    receiver.code = 503
    append(checkout, "launch", number=33)
    notify(checkout, "retry", code=1)
    notify(checkout, "disable")
    rejected = notify(checkout, "enable", "--webhook", input=receiver.url + "2", code=1)
    assert "pending" in rejected.stderr
    notify(checkout, "enable", "--webhook", input=receiver.url)
    receiver.code = 204
    notify(checkout, "retry")
    assert receiver.receipts[0] == receiver.receipts[1]


def test_disabled_subscription_with_stale_route_cannot_send_a_test(checkout, receiver):
    notify(checkout, "enable", "--webhook", input=receiver.url)
    database, = (Path(checkout[1]["HOME"]) / "notifications").glob("*/inbox.sqlite")
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE subscription SET mode='off'")
    notify(checkout, "test", code=1)
    assert not receiver.receipts


def test_pending_without_subscription_cannot_be_reassigned(checkout, receiver):
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "launch", number=33)
    receiver.code = 503
    notify(checkout, "retry", code=1)
    receiver.code = 204
    database, = (Path(checkout[1]["HOME"]) / "notifications").glob("*/inbox.sqlite")
    with closing(sqlite3.connect(database)) as db:
        with db:
            db.execute("DELETE FROM subscription")
        for destination in (receiver.url + "2", receiver.url):
            rejected = notify(checkout, "enable", "--webhook", input=destination, code=1)
            assert "pending" in rejected.stderr and "private-key" not in rejected.stderr
        assert not db.execute("SELECT * FROM subscription").fetchall()
    notify(checkout, "retry", code=1)
    assert "1 pending" in notify(checkout).stdout
    assert len(receiver.receipts) == 1


def test_overlapping_sender_cannot_double_post_or_move_cursor(checkout, receiver):
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "launch", number=33)
    receiver.release.clear()
    with retry_process(checkout) as first:
        try:
            assert receiver.arrived.wait(10)
            other = notify(checkout, "retry", code=1)
            assert "busy" in other.stderr
            assert "1 pending" in notify(checkout).stdout
        finally:
            receiver.release.set()
        assert first.wait(timeout=10) == 0
    notify(checkout, "retry")
    assert len(receiver.receipts) == 1


@pytest.mark.parametrize("watch", [False, True], ids=["retry", "observer"])
def test_parent_death_before_post_keeps_delivery_exclusive_and_bounded(
    checkout, receiver, stalled_resolver, watch,
):
    import tick

    repo, env = checkout
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "launch", number=54)

    command = ([sys.executable, "-I", "-B", str(stalled_resolver), "_watch"] if watch
               else ["bash", str(LAUNCHER), "notify", "retry"])
    with subprocess.Popen(command, cwd=repo, env=env, stdin=subprocess.PIPE, start_new_session=True) as parent:
        try:
            deadline = time.monotonic() + 10
            while not (repo / "resolving").exists():
                assert parent.poll() is None and time.monotonic() < deadline
                time.sleep(0.02)
            parent.kill()
            parent.wait(timeout=5)
            if watch:
                tick._finish_notifications(parent)
            for action in ("disable", "retry"):
                assert "busy" in notify(checkout, action, code=1).stderr

            database, = (Path(env["HOME"]) / "notifications").glob("*/inbox.sqlite")
            wait_for_lock(database.parent / "delivery.lock", timeout=6)
        finally:
            if parent.poll() is None:
                parent.kill()
    notify(checkout, "disable")
    assert "1 pending" in notify(checkout).stdout
    assert not receiver.receipts


def test_interrupted_after_send_retries_same_identity(checkout, receiver):
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "launch", number=55)
    receiver.release.clear()
    with retry_process(checkout) as proc:
        try:
            assert receiver.arrived.wait(10)
            proc.kill()
            proc.wait(timeout=5)
        finally:
            receiver.release.set()
    assert "1 pending" in notify(checkout).stdout
    notify(checkout, "retry")
    assert len(receiver.receipts) == 2
    assert receiver.receipts[0] == receiver.receipts[1]
    assert receiver.headers_seen[0]["Idempotency-Key"] == json.loads(receiver.receipts[1][1])["id"]


def test_hung_receiver_does_not_hold_tick_lock_or_change_loop_exit(checkout, receiver):
    repo, env = checkout
    notify(checkout, "enable", "--webhook", input=receiver.url)
    receiver.release.clear()
    with subprocess.Popen(["bash", str(LAUNCHER), "tick", "--loop", "pr:7"],
                          cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, start_new_session=True) as proc:
        try:
            assert receiver.arrived.wait(30)
            # A normal watch poll can see the stop before the macOS alert
            # finishes. Require lock release while the receiver still waits.
            wait_for_lock(repo / ".claude/worktrees/.tick.lock", timeout=2.5)
            _, stderr = proc.communicate(timeout=10)
        finally:
            receiver.release.set()
    assert proc.returncode == 0 and "stop=true" in stderr
    assert "pending" in stderr and "1 pending" in notify(checkout).stdout


def test_active_watch_backs_off_and_disable_stops_future_sends(checkout, receiver):
    notify(checkout, "enable", "--webhook", input=receiver.url)
    receiver.code = 503
    append(checkout, "launch", number=55)
    with subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).with_name("notifications.py")),
                           "_watch"], cwd=checkout[0], env=checkout[1], stdin=subprocess.PIPE) as proc:
        try:
            assert receiver.arrived.wait(10)
            receiver.arrived.clear()
            assert not receiver.arrived.wait(2.5), "unavailable receiver called every poll"
            notify(checkout, "disable")
            append(checkout, "launch", number=56)
            proc.wait(timeout=5)
        finally:
            proc.stdin.close()
    assert len(receiver.receipts) == 1
    assert "1 pending" in notify(checkout).stdout


def test_observer_records_startup_failure_without_changing_refusal(checkout, receiver):
    repo, env = checkout
    notify(checkout, "enable", "--webhook", input=receiver.url)
    Path(env["PR_PIPELINE_CONFIG"]).write_text("bad = [")
    result = subprocess.run(["bash", str(LAUNCHER), "tick", "--loop", "#7"],
                            cwd=repo, env=env, text=True, capture_output=True, timeout=30)
    assert result.returncode == 3, result.stderr
    assert [json.loads(data)["event"] for _, data in receiver.receipts] == ["startup_failure"]


def test_observer_can_resume_after_log_read_failure(checkout, receiver):
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "launch", number=55)
    receiver.code = 503
    notify(checkout, "retry", code=1)
    receiver.code = 204
    log_path(checkout).unlink()
    log_path(checkout).mkdir()
    result = notify(checkout, "retry", code=1)
    assert "history" in result.stderr and "0 pending" in notify(checkout).stdout
    assert receiver.receipts[0] == receiver.receipts[1]



def test_inbox_and_checkpoint_rollback_together(checkout, receiver):
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "notify_terminal_label", number=11, entity="pr", label="ai:ready-for-human")
    database, = (Path(checkout[1]["HOME"]) / "notifications").glob("*/inbox.sqlite")
    with closing(sqlite3.connect(database)) as db:
        cursor = db.execute("SELECT cursor FROM subscription").fetchone()
        db.execute("""CREATE TRIGGER stop_update BEFORE UPDATE OF cursor ON subscription
                      BEGIN SELECT RAISE(ABORT, 'no room'); END""")
        notify(checkout, "retry", code=1)
        assert not receiver.receipts
        assert db.execute("SELECT cursor FROM subscription").fetchone() == cursor
        assert not db.execute("SELECT * FROM alerts").fetchall()
        db.execute("DROP TRIGGER stop_update")
    notify(checkout, "retry")
    assert len(receiver.receipts) == 1


def test_rejected_linked_worktree_config_and_alias(checkout, tmp_path, receiver):
    repo, env = checkout
    linked = tmp_path / "linked"
    subprocess.run(["git", "worktree", "add", "--detach", str(linked)], cwd=repo,
                   capture_output=True, check=True)
    env["PR_PIPELINE_CONFIG"] = str(linked / "operator.toml")
    notify((linked, env), "enable", "--webhook", input=receiver.url, code=1)
    assert not (linked / "notifications").exists()
    env["PR_PIPELINE_CONFIG"] = str(Path(env["HOME"]) / "operator.toml")
    notify((linked, env), "enable")
    append(checkout, "launch", number=11)
    notify(checkout, "retry")
    assert "PR #11" in notify((linked, env)).stdout


def test_notify_never_forwards_a_checkout_supplied_endpoint(checkout, receiver):
    repo, env = checkout
    config_dir = Path(env["HOME"]) / "notifications"
    fake = repo / "notifications"
    fake.mkdir(mode=0o700)
    config_dir.symlink_to(fake)
    notify(checkout, "enable", "--webhook", input=receiver.url, code=1)
    assert not list(fake.iterdir())
    run_until_reported_stop(*checkout, ["--loop", "pr:7"])
    assert not receiver.receipts


def test_observer_exit_with_pending_never_starves_a_new_stop(checkout, receiver):
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "launch", number=57)
    receiver.code = 503
    result = run_until_reported_stop(*checkout, ["--loop", "pr:7"])
    assert "stop=true" in result
    assert "2 pending" in notify(checkout).stdout
    receiver.code = 204
    notify(checkout, "retry")
    assert [json.loads(data)["event"] for _, data in receiver.receipts[-2:]] == ["launch", "stopped"]


def test_stop_summary_uses_only_known_outcomes_and_direct_pr_link(checkout, receiver):
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "loop_target_stop", reason="target issue #225: pr #226 ai:max-iterations; hidden")
    append(checkout, "loop_only_stop", reason="--only #5,pr:7: issue #5 ai:ready-for-human; "
           "pr #7 ai:needs-human-decision; --only list settled: hidden")
    append(checkout, "loop_only_stop", reason="--only #5: issue #5 no ai: label; --only list exhausted: hidden")
    append(checkout, "loop_quiescent_stop", reason="hidden")
    notify(checkout, "retry")
    messages = [json.loads(data) for _, data in receiver.receipts]
    assert "hidden" not in str(messages)
    assert "issue #225" in messages[0]["message"] and "review limit" in messages[0]["message"]
    assert messages[0]["url"].endswith("/pull/226")
    assert "settled" in messages[1]["message"]
    assert "exhausted" in messages[2]["message"]
    assert "idle" in messages[3]["message"]


def test_push_updates_one_item_without_overwriting_other_items(checkout, receiver):
    notify(checkout, "enable", "--ntfy", input=receiver.url)
    append(checkout, "launch", number=225, stage="implement")
    append(checkout, "launch", number=226)
    append(checkout, "notify_terminal_label", number=226, entity="pr", label="ai:max-iterations")
    append(checkout, "loop_target_stop", reason="target issue #225: pr #226 ai:max-iterations; hidden")
    append(checkout, "tick_crash")
    notify(checkout, "retry")
    issue, review, terminal, stop, crash = receiver.headers_seen
    assert issue["X-Sequence-ID"] and issue["X-Sequence-ID"] != review["X-Sequence-ID"]
    assert review["X-Sequence-ID"] == terminal["X-Sequence-ID"] == stop["X-Sequence-ID"]
    assert "X-Sequence-ID" not in crash
    assert len({h["Idempotency-Key"] for h in receiver.headers_seen}) == 5


def test_unknown_subscription_cannot_redirect_or_move_the_cursor(checkout, receiver):
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "launch", number=33)
    database, = (Path(checkout[1]["HOME"]) / "notifications").glob("*/inbox.sqlite")
    with closing(sqlite3.connect(database)) as db:
        cursor = db.execute("SELECT cursor FROM subscription").fetchone()
        with db:
            db.execute("UPDATE subscription SET route=?", (receiver.url + "2",))
        result = notify(checkout, "retry", code=1)
        assert not receiver.receipts
        assert "private-key" not in result.stdout + result.stderr
        assert db.execute("SELECT cursor FROM subscription").fetchone() == cursor


def test_existing_cursor_gains_a_checksum_without_replaying_history(checkout, receiver):
    append(checkout, "launch", number=500)
    notify(checkout, "enable", "--webhook", input=receiver.url)
    database, = (Path(checkout[1]["HOME"]) / "notifications").glob("*/inbox.sqlite")
    with closing(sqlite3.connect(database)) as db:
        original = db.execute("SELECT cursor FROM subscription").fetchone()[0]
        state = json.loads(original)
        state.pop("checksum")
        state.pop("alert_ids")
        state["files"][0].pop("at_enable", None)
        state["files"][0].pop("skipped")
        with db:
            db.execute("UPDATE subscription SET cursor=?", (json.dumps(state),))
        log = log_path(checkout)
        hidden = log.rename(log.with_suffix(".away"))
        notify(checkout, "retry")
        during_gap = json.loads(db.execute("SELECT cursor FROM subscription").fetchone()[0])
        checksum = during_gap.pop("checksum")
        assert checksum == hashlib.sha256(json.dumps(during_gap, sort_keys=True).encode()).hexdigest()
        assert during_gap["files"][0]["at_enable"] is True
        hidden.rename(log)
        append(checkout, "launch", number=501)
        notify(checkout, "retry")
        upgraded = json.loads(db.execute("SELECT cursor FROM subscription").fetchone()[0])
        assert upgraded["files"][0]["skipped"] == json.loads(original)["files"][0]["skipped"]
        log.write_text(log.read_text().replace("501", "502"))
        notify(checkout, "retry")
    assert [json.loads(data)["message"] for _, data in receiver.receipts] == [
        "PR #501 reviewer started", "PR #502 reviewer started"]


def test_upgrade_refuses_to_guess_skipped_records_after_rewrite(checkout, receiver):
    append(checkout, "launch", number=500)
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "launch", number=501)
    notify(checkout, "retry")
    database, = (Path(checkout[1]["HOME"]) / "notifications").glob("*/inbox.sqlite")
    with closing(sqlite3.connect(database)) as db:
        state = json.loads(db.execute("SELECT cursor FROM subscription").fetchone()[0])
        state.pop("checksum")
        state["files"][0].pop("skipped")
        state["checksum"] = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
        with db:
            db.execute("UPDATE subscription SET cursor=?", (json.dumps(state),))
        log = log_path(checkout)
        original = log.read_bytes()
        log.write_bytes(original.replace(b"501", b"502"))
        failed = notify(checkout, "retry", code=1)
        assert "cursor" in failed.stderr and "re-enable" in failed.stderr
        assert db.execute("SELECT cursor FROM subscription").fetchone() == (json.dumps(state),)
        log.write_bytes(original)
        notify(checkout, "retry")
        log.write_bytes(original.replace(b"501", b"502"))
        notify(checkout, "retry")
    assert [json.loads(data)["message"] for _, data in receiver.receipts] == [
        "PR #501 reviewer started", "PR #502 reviewer started"]


@pytest.mark.parametrize("damage", [
    "missing", "short digest", "undelivered", "changed digest", "invalid flag", "unknown alert IDs",
    "invalid skipped ID", "missing checksum",
])
def test_invalid_cursor_cannot_export_history_and_can_be_reset(checkout, receiver, damage):
    append(checkout, "launch", number=500)
    notify(checkout, "enable", "--webhook", input=receiver.url)
    database, = (Path(checkout[1]["HOME"]) / "notifications").glob("*/inbox.sqlite")
    with closing(sqlite3.connect(database)) as db:
        state = json.loads(db.execute("SELECT cursor FROM subscription").fetchone()[0])
        if damage in {"short digest", "undelivered", "invalid flag"}:
            state.pop("checksum", None)  # Also reject malformed pre-checksum cursors.
            state["files"][0].pop("skipped")
        if damage == "short digest":
            state["files"][0]["digest"] = "00"
        elif damage == "undelivered":
            state["files"][0]["undelivered"] = [0]
        elif damage == "changed digest":
            state["files"][0]["digest"] = "00" * 32
        elif damage == "invalid flag":
            state["files"][0]["at_enable"] = 0
        elif damage == "missing checksum":
            state.pop("checksum")
        elif damage in {"unknown alert IDs", "invalid skipped ID"}:
            state.pop("checksum")
            if damage == "unknown alert IDs":
                state["alert_ids"] = "unknown"
            else:
                state["files"][0]["skipped"] = ["0:0:0:" + "a" * 64]
            state["checksum"] = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
        cursor = None if damage == "missing" else json.dumps(state)
        with db:
            db.execute("UPDATE subscription SET cursor=?", (cursor,))
        failure = notify(checkout, "retry", code=1)
        assert not receiver.receipts
        assert "Traceback" not in failure.stderr and "cursor" in failure.stderr
        assert db.execute("SELECT cursor FROM subscription").fetchone() == (cursor,)
        assert not db.execute("SELECT * FROM alerts").fetchall()

    notify(checkout, "disable")
    notify(checkout, "enable", "--webhook", input=receiver.url)
    append(checkout, "launch", number=501)
    notify(checkout, "retry")
    (_, data), = receiver.receipts
    assert "PR #501" in json.loads(data)["message"]


def test_disabled_and_invalid_notifications_leave_real_loop_results_alone(checkout, receiver):
    repo, env = checkout
    result = run_until_reported_stop(repo, env, ["--loop", "pr:7"])
    assert "stop=true" in result and not (Path(env["HOME"]) / "notifications").exists()
    notify(checkout, "enable", "--webhook", input=receiver.url)
    database, = (Path(env["HOME"]) / "notifications").glob("*/inbox.sqlite")
    database.write_bytes(b"malformed")
    result = run_until_reported_stop(repo, env, ["--loop", "pr:7"])
    assert "stop=true" in result and "pr-pipeline notify" in result
    assert not receiver.receipts


def test_shutdown_timeout_stops_the_owned_sender_group(monkeypatch):
    import tick

    # Start an isolated observer with a sender. An inherited pipe remains open
    # until both processes exit, even if the group leader has already gone.
    code = """
import subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
print(child.pid, flush=True)
child.wait()
"""
    with subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          start_new_session=True) as observer:
        sender = int(observer.stdout.readline())
        original = observer.wait

        def short_wait(timeout=None):
            return original(timeout=0.1 if timeout == 8 else timeout)

        try:
            monkeypatch.setattr(observer, "wait", short_wait)
            tick._finish_notifications(observer)
            assert select.select([observer.stdout], [], [], 1)[0], "surviving sender still owns pipe"
            assert observer.stdout.read() == b""
        finally:
            if not select.select([observer.stdout], [], [], 0)[0]:
                os.kill(sender, signal.SIGKILL)


# --- Helpers ---


def wait_for_lock(path, timeout):
    with path.open() as lock:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                assert time.monotonic() < deadline, f"{path.name} still held"
                time.sleep(0.02)


def retry_process(checkout):
    repo, env = checkout
    return subprocess.Popen(["bash", str(LAUNCHER), "notify", "retry"], cwd=repo, env=env)



def log_path(checkout):
    return checkout[0] / ".claude/worktrees/.tick-log/tick-001.jsonl"


def append(checkout, action, *, number=None, stage="review", reason="private-key", **details):
    path = log_path(checkout)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as out:
        print(json.dumps(dict(ts=1797474490, pr=number, action=action, stage=stage, reason=reason,
                              details=details)), file=out)



def notify(checkout, *args, input="", code=0):
    repo, env = checkout
    result = subprocess.run(["bash", str(LAUNCHER), "notify", *args], cwd=repo, env=env,
                            input=input, text=True, capture_output=True, timeout=15)
    assert result.returncode == code, (result.stdout, result.stderr)
    return result
