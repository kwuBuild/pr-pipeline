"""Offline checks of the ladder's plugin stages (L1, L4) and session evidence.

test_validation_stages.py runs L2 and L3.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


LADDER = Path(__file__).resolve().parents[3] / "validation"


@pytest.fixture
def upgrade(tmp_path):
    """Run the complete L4 script with real local git and a canned CLI."""
    work = tmp_path / "work"
    work.mkdir()
    bins = tmp_path / "bin"
    bins.mkdir()
    env = dict(os.environ, LADDER_WORK=str(work), PATH=f"{bins}:{os.environ['PATH']}")
    env.update(GIT_AUTHOR_NAME="Ladder test", GIT_AUTHOR_EMAIL="test@example.invalid",
               GIT_COMMITTER_NAME="Ladder test", GIT_COMMITTER_EMAIL="test@example.invalid")
    remote = tmp_path / "remote.git"
    git("init", "--bare", str(remote), env=env)
    source = work / "l4-source"
    git("clone", str(remote), str(source), env=env)
    (source / ".claude-plugin").mkdir()
    (source / ".claude-plugin/plugin.json").write_text('{"version": "0.1.0"}\n')
    git("-C", str(source), "add", ".", env=env)
    git("-C", str(source), "commit", "-m", "seed", env=env)
    git("-C", str(source), "push", "-u", "origin", "HEAD", env=env)
    for version in ("0.1.0", "0.1.1"):
        root = work / "plugins/cache/pr-pipeline" / version
        (root / ".claude-plugin").mkdir(parents=True)
        (root / ".claude-plugin/plugin.json").write_text(json.dumps({"version": version}))
        (root / "skills/tick").mkdir(parents=True)
        shutil.copy(LADDER.parent / "skills/tick/resolve-python.sh", root / "skills/tick/")
        (root / "skills/tick/lib").mkdir()
        (root / "skills/tick/lib/test_skill_contract.py").write_text(
            '_PUBLISHED_SKILLS = frozenset({"pr-pipeline:status"})\n',
        )
        (root / "skills/status").mkdir()
        (root / "skills/status/status.sh").write_text(
            'echo "PR PIPELINE"\n'
            'echo "LOOP PROCESS: unavailable · record_present=false · record_missing"\n'
            "[ -z \"${DASHBOARD_FAULT:-}\" ] || echo '  (unavailable — GitHub read failed)'\n",
        )
    config = work / "operator.toml"
    config.write_text('[operator]\nlogin = "test-owner"\n')
    env["PR_PIPELINE_CONFIG"] = str(config)
    env["CLAUDE_CONFIG_DIR"] = str(work)
    executable(bins / "gh", "raise SystemExit('unexpected GitHub call')\n")
    executable(bins / "claude", '''
import json, os, pathlib, sys
work = pathlib.Path(os.environ["LADDER_WORK"])
args = sys.argv[1:]
if args[:2] == ["plugin", "list"]:
    version = "0.1.1" if (work / "updated").exists() else "0.1.0"
    print(json.dumps([{"id":"pr-pipeline@pr-pipeline", "scope":"local",
        "projectPath":str(work / "unrelated"), "version":version,
        "installPath":str(work / "plugins/cache/pr-pipeline" / version)}]))
elif args[:2] == ["plugin", "update"]:
    (work / "updated").touch()
elif args[:3] == ["plugin", "marketplace", "update"]:
    pass
elif args[:3] == ["plugin", "marketplace", "add"] or args[:2] == ["plugin", "install"]:
    pass
elif args[:2] == ["plugin", "details"]:
    print("Skills (1) pr-pipeline:status")
elif args[0] == "-p":
    print((work / "transcript.jsonl").read_text(), end="")
    sys.exit(int(os.environ.get("SESSION_EXIT", "0")))
else:
    raise SystemExit(f"unexpected Claude call: {args}")
''')
    return work, env


@pytest.mark.parametrize("failure", [
    None, "denied", "missing-result", "failed-command", "failed-session",
    "cli-exit", "malformed", "missing-completion",
])
def test_upgrade_requires_successful_execution(upgrade, failure):
    work, env = upgrade
    command = f"bash {work}/plugins/cache/pr-pipeline/0.1.1/skills/status/status.sh"
    events = transcript("Bash", {"command": command})
    if failure == "denied":
        events[1]["message"]["content"][0].update(is_error=True, content="Permission denied")
    elif failure == "missing-result":
        del events[1]
    elif failure == "failed-command":
        events[1]["message"]["content"][0].update(is_error=True, content="Exit code 1")
    elif failure == "failed-session":
        events[-1].update(subtype="error_during_execution", is_error=True)
    elif failure == "missing-completion":
        events.pop()
    elif failure == "cli-exit":
        env["SESSION_EXIT"] = "1"
    write_jsonl(work / "transcript.jsonl", events)
    if failure == "malformed":
        with (work / "transcript.jsonl").open("a") as stream:
            stream.write("{truncated\n")
    result = subprocess.run(
        ["bash", str(LADDER / "l4-upgrade.sh"), "fixture/plugin"],
        env=env, text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == (1 if failure else 0), result.stdout + result.stderr
    assert ("RESULT  L4 FAILED" if failure else "RESULT  L4 passed") in result.stdout
    assert (work / "operator.toml").read_text() == '[operator]\nlogin = "test-owner"\n'


@pytest.mark.parametrize("failure", [None, "cli-exit", "missing-completion", "failed-read"])
def test_install_smoke_uses_the_session_gate(upgrade, failure):
    work, env = upgrade
    command = f"bash {work}/plugins/cache/pr-pipeline/0.1.0/skills/status/status.sh"
    events = transcript("Bash", {"command": command})
    if failure == "cli-exit":
        env["SESSION_EXIT"] = "1"
    elif failure == "missing-completion":
        events.pop()
    elif failure == "failed-read":
        env["DASHBOARD_FAULT"] = "1"
    write_jsonl(work / "transcript.jsonl", events)
    result = subprocess.run(
        ["bash", str(LADDER / "l1-install-smoke.sh"), "fixture/plugin"],
        env=env, text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == (1 if failure else 0), result.stdout + result.stderr


@pytest.mark.parametrize("extra", ["permission-denied", "earlier-result", "hook"])
def test_session_gate_accepts_events_that_real_streams_hold(tmp_path, extra):
    events = transcript("Bash", {"command": "bash status.sh"})
    if extra == "permission-denied":
        events.insert(0, {"type": "system", "subtype": "permission_denied", "message": "Denied: Bash"})
    elif extra == "earlier-result":
        # A finished background task re-enters the session after a result.
        events.insert(0, {"type": "result", "subtype": "success", "is_error": False})
    else:
        events.append({"type": "system", "subtype": "hook_response", "message": None})
    checked = session_report(tmp_path, events)
    assert checked.returncode == 0, checked.stderr
    assert json.loads(checked.stdout)["bash"][0]["command"] == "bash status.sh"


@pytest.mark.parametrize("case", ["work-after-result", "failed-last-result", "other-command"])
def test_session_gate_rejects_an_unproven_dashboard_run(tmp_path, case):
    events = transcript("Bash", {"command": "bash status.sh"})
    if case == "work-after-result":
        events.append({"type": "assistant", "message": {"content": [{"type": "text", "text": "More."}]}})
    elif case == "failed-last-result":
        events.append({"type": "result", "subtype": "error_during_execution", "is_error": True})
    else:
        events = transcript("Bash", {"command": "bash /old-install/status.sh"})
    checked = session_report(tmp_path, events)
    assert checked.returncode == 1
    if case == "other-command":
        assert "ran: bash /old-install/status.sh" in checked.stderr


def test_audit_gate_accepts_the_real_collectors_controller_record(tmp_path):
    checkout = tmp_path / "target"
    checkout.mkdir()
    log = tmp_path / "opened.jsonl"
    env = dict(os.environ, PYTHONPATH=str(LADDER / "stubs"), OPEN_AUDIT_LOG=str(log))
    # Invalid mode stops before startup/dispatch. It still executes the real
    # installed-style launcher and tick source under the actual audit hook.
    result = subprocess.run(
        ["bash", str(LADDER.parent / "skills/tick/tick.sh"), "--permission-mode", "invalid"],
        cwd=checkout, env=env, text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 1 and "--permission-mode" in result.stderr
    checked = subprocess.run(
        [sys.executable, str(LADDER / "evidence.py"), "audit", str(log), str(checkout), str(LADDER.parent)],
        text=True, capture_output=True, timeout=10,
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr


# --- Helpers ---


def executable(path, body):
    path.write_text(f"#!{sys.executable}\n" + body)
    path.chmod(0o755)


def git(*args, env):
    return subprocess.run(["git", *args], env=env, check=True, capture_output=True, text=True)


def session_report(tmp_path, events):
    write_jsonl(tmp_path / "stream.jsonl", events)
    return subprocess.run(
        [sys.executable, str(LADDER / "session_report.py"), str(tmp_path / "stream.jsonl"),
         "--dashboard-command", "bash status.sh"],
        text=True, capture_output=True, timeout=10,
    )


def write_jsonl(path, events):
    path.write_text("".join(json.dumps(event) + "\n" for event in events))


def transcript(name, inputs):
    return [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "call-1", "name": name, "input": inputs},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "call-1", "is_error": False,
             "content": "PR PIPELINE"},
        ]}},
        {"type": "result", "subtype": "success", "is_error": False},
    ]
