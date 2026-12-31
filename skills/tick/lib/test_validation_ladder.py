"""Offline checks of the ladder's plugin stages (L0, L1, L4) and session evidence.

test_validation_stages.py runs L2 and L3.
"""

from __future__ import annotations

import functools
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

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
    # `previous` is an earlier candidate at the same version. Its checkout is
    # still in the workspace.
    for name in ("plugin", "previous"):
        remote, source = tmp_path / f"fixture/{name}.git", work / "l4-source"
        shutil.rmtree(source, ignore_errors=True)
        git("init", "--bare", str(remote), env=env)
        git("clone", str(remote), str(source), env=env)
        (source / ".claude-plugin").mkdir()
        for manifest in MANIFESTS:
            (source / manifest).write_text('{"version": "0.1.0"}\n')
        (source / "skills/tick/lib").mkdir(parents=True)
        shutil.copy(LADDER.parent / "skills/tick/resolve-python.sh", source / "skills/tick/")
        (source / "skills/tick/lib/test_skill_contract.py").write_text(
            '_PUBLISHED_SKILLS = frozenset({"pr-pipeline:status"})\n',
        )
        # The shipped dashboard runs, so its real format is what the gates read.
        (source / "skills/status").mkdir()
        (source / "skills/status/status.sh").write_text(
            f'# {name}\nexec bash "{LADDER.parent}/skills/status/status.sh"\n')
        git("-C", str(source), "add", ".", env=env)
        git("-C", str(source), "commit", "-m", "seed", env=env)
        git("-C", str(source), "push", "-u", "origin", "HEAD", env=env)
        if name == "plugin":
            # L0 recorded these files, and the first install copied them.
            (work / "candidate-tree").write_text(
                git("-C", str(source), "rev-parse", "HEAD^{tree}", env=env).stdout)
            shutil.copytree(source, work / "plugins/cache/pr-pipeline/0.1.0",
                            ignore=shutil.ignore_patterns(".git"))
    config = work / "operator.toml"
    config.write_text(CONFIG)
    env["PR_PIPELINE_CONFIG"] = str(config)
    env["CLAUDE_CONFIG_DIR"] = str(work)
    executable(bins / "gh", f'''
import os, subprocess, sys
if sys.argv[1] == "api" and "issues?state=open" in " ".join(sys.argv):
    if os.environ.get("DASHBOARD_FAULT") == "unavailable":
        sys.exit("HTTP 502")
    print(os.environ.get("DASHBOARD_ITEMS", "[[]]"))
    sys.exit(0)
if sys.argv[1:3] != ["repo", "clone"]:
    sys.exit("unexpected GitHub call")
sys.exit(subprocess.call(["git", "clone", "-q", "{tmp_path}/" + sys.argv[3] + ".git", sys.argv[4]]))
''')
    executable(bins / "claude", '''
import json, os, pathlib, shutil, subprocess, sys
work = pathlib.Path(os.environ["LADDER_WORK"])
args = sys.argv[1:]
if args[:2] == ["plugin", "list"]:
    version = "0.1.1" if (work / "updated").exists() else "0.1.0"
    print(json.dumps([{"id":"pr-pipeline@pr-pipeline", "scope":"local",
        "projectPath":str(work / "unrelated"), "version":version,
        "installPath":str(work / "plugins/cache/pr-pipeline" / version)}]))
elif args[:2] == ["plugin", "update"]:
    (work / "updated").touch()
    new = work / "plugins/cache/pr-pipeline/0.1.1"
    subprocess.run(["git", "clone", "-q", str(work.parent / "fixture/plugin.git"), str(new)], check=True)
    shutil.rmtree(new / ".git")
    if os.environ.get("UPDATE_FAULT") == "stale":
        # The new version number, on the previous version's code.
        (new / "skills/status/status.sh").write_text("echo old\\n")
    config = pathlib.Path(os.environ["PR_PIPELINE_CONFIG"])
    fault = os.environ.get("CONFIG_FAULT")
    if fault == "deleted":
        config.unlink()
    elif fault == "modified":
        config.write_text(config.read_text().replace("dontAsk", "auto"))
    elif fault == "unreadable":
        config.chmod(0)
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
    events = dashboard_run(work, "0.1.1")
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
    result = run_upgrade(env)
    assert result.returncode == (1 if failure else 0), result.stdout + result.stderr
    assert ("RESULT  L4 FAILED" if failure else "RESULT  L4 passed") in result.stdout
    assert (work / "operator.toml").read_text() == CONFIG


@pytest.mark.parametrize("targets", [(), ("Test-Owner/Target",)])
def test_upgrade_publishes_one_consistent_bump_to_the_named_source(upgrade, targets):
    work, env = upgrade
    write_jsonl(work / "transcript.jsonl", dashboard_run(work, "0.1.1"))
    plugin, previous = (work.parent / f"fixture/{name}.git" for name in ("plugin", "previous"))
    seeded = history(previous)
    result = run_upgrade(env, *targets)
    assert result.returncode == 0, result.stdout + result.stderr
    assert history(previous) == seeded
    assert len(history(plugin)) == 2
    for manifest in MANIFESTS:
        assert json.loads(git("-C", str(plugin), "show", f"HEAD:{manifest}", env=env).stdout) == {"version": "0.1.1"}


@pytest.mark.parametrize("fault", ["deleted", "modified", "unreadable"])
def test_upgrade_fails_when_the_config_does_not_survive(upgrade, fault):
    if fault == "unreadable" and os.geteuid() == 0:
        pytest.skip("root reads every file")
    work, env = upgrade
    write_jsonl(work / "transcript.jsonl", dashboard_run(work, "0.1.1"))
    result = run_upgrade({**env, "CONFIG_FAULT": fault})
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAIL  operator config unchanged" in result.stdout


@pytest.mark.parametrize(("problem", "reason"), [
    ("missing-config", "no saved configuration"), ("directory-config", "no saved configuration"),
    ("unreadable-config", "no saved configuration"), ("malformed-config", "no saved configuration"),
    ("no-login", "has no operator login"), ("no-targets", "configures no target"),
    ("unconfigured-target", "does not configure test-owner/another-target"),
    ("drifted-manifest", "version 0.0.9 in plugin.json"), ("missing-manifest", "version unknown in plugin.json"),
    ("other-source", "does not hold the candidate that L0 tested"),
    ("other-install", "the install is not the candidate"), ("no-candidate", "run L0 first"),
    ("engine-in-flight", "issue-7"),
])
def test_upgrade_publishes_nothing_when_it_cannot_prove_the_result(upgrade, problem, reason):
    if problem == "unreadable-config" and os.geteuid() == 0:
        pytest.skip("root reads every file")
    work, env = upgrade
    write_jsonl(work / "transcript.jsonl", dashboard_run(work, "0.1.1"))
    config = work / "operator.toml"
    targets = []
    if problem == "missing-config":
        env["PR_PIPELINE_CONFIG"] = str(work / "operater.toml")
    elif problem == "directory-config":
        env["PR_PIPELINE_CONFIG"] = str(work)
    elif problem == "unreadable-config":
        config.chmod(0)
    elif problem == "malformed-config":
        config.write_text("[operator\n")
    elif problem == "no-login":
        config.write_text(CONFIG.replace("login", "name"))
    elif problem == "no-targets":
        config.write_text(CONFIG.split("[repos")[0])
    elif problem == "unconfigured-target":
        targets = ["Test-Owner/target", "test-owner/another-target"]
    elif problem == "engine-in-flight":
        # The installed reader answers. An L3 run left this engine behind.
        lib = work / "plugins/cache/pr-pipeline/0.1.0/skills/tick/lib"
        shutil.rmtree(lib)
        lib.symlink_to(LADDER.parent / "skills/tick/lib")
        held = work / "l3-test-owner-target/checkout/.claude/worktrees/issue-7"
        held.mkdir(parents=True)
        (held / "dispatch.json").write_text("{}")
    elif problem == "other-install":
        (work / "plugins/cache/pr-pipeline/0.1.0/skills/status/status.sh").write_text("echo other\n")
    elif problem == "no-candidate":
        (work / "candidate-tree").write_text("")
    else:
        source = work.parent / "drift"
        git("clone", str(work.parent / "fixture/plugin.git"), str(source), env=env)
        if problem == "drifted-manifest":
            (source / "plugin.json").write_text('{"version": "0.0.9"}\n')
        elif problem == "missing-manifest":
            (source / "plugin.json").unlink()
        else:
            (source / "skills/status/status.sh").write_text("echo other\n")
        git("-C", str(source), "commit", "-am", "drift", env=env)
        git("-C", str(source), "push", env=env)
        if problem != "other-source":
            # L0 tested these manifests, and L1 installed them.
            (work / "candidate-tree").write_text(
                git("-C", str(source), "rev-parse", "HEAD^{tree}", env=env).stdout)
            installed = work / "plugins/cache/pr-pipeline/0.1.0"
            shutil.rmtree(installed)
            shutil.copytree(source, installed, ignore=shutil.ignore_patterns(".git"))
    plugin = work.parent / "fixture/plugin.git"
    published = history(plugin)
    result = run_upgrade(env, *targets)
    assert result.returncode == 2, result.stdout + result.stderr
    assert reason in result.stderr
    assert history(plugin) == published
    assert not (work / "updated").exists()


def test_upgrade_fails_when_the_new_version_holds_other_code(upgrade):
    work, env = upgrade
    write_jsonl(work / "transcript.jsonl", dashboard_run(work, "0.1.1"))
    result = run_upgrade({**env, "UPDATE_FAULT": "stale"})
    assert result.returncode == 1, result.stdout + result.stderr
    failures = [line for line in result.stdout.splitlines() if line.startswith("FAIL ")]
    assert len(failures) == 1 and "the updated files are the published bump's" in failures[0], failures
    assert "status.sh" in failures[0]


@pytest.mark.parametrize("passes", [True, False])
def test_static_stage_records_only_a_candidate_that_passed(tmp_path, passes):
    source, work = tmp_path / "source", tmp_path / "work"
    shutil.copytree(LADDER, source / "validation", ignore=shutil.ignore_patterns("__pycache__"))
    (source / "skills").mkdir()
    (source / "skills/test_candidate.py").write_text(f"def test_candidate():\n    assert {passes}\n")
    env = dict(os.environ, LADDER_WORK=str(work), PYTHON=sys.executable,
               GIT_AUTHOR_NAME="Ladder test", GIT_AUTHOR_EMAIL="test@example.invalid",
               GIT_COMMITTER_NAME="Ladder test", GIT_COMMITTER_EMAIL="test@example.invalid")
    git("init", "-q", str(source), env=env)
    git("-C", str(source), "add", ".", env=env)
    git("-C", str(source), "commit", "-qm", "candidate", env=env)
    work.mkdir()
    (work / "candidate-tree").write_text("an earlier candidate\n")
    result = subprocess.run(["bash", str(source / "validation/l0-static.sh")], env=env,
                            text=True, capture_output=True, timeout=60)
    assert result.returncode == (0 if passes else 1), result.stdout + result.stderr
    tree = git("-C", str(source), "rev-parse", "HEAD^{tree}", env=env).stdout
    assert (work / "candidate-tree").read_text() == (tree if passes else "")


@pytest.mark.parametrize(("worktrees", "held"), [("absent", ""), ("empty", ""), ("unbound", "issue-7"),
                                                 ("unreadable", None)])
def test_unknown_engine_state_is_never_read_as_no_engine(tmp_path, worktrees, held):
    state = tmp_path / ".claude/worktrees"
    state.parent.mkdir()
    if worktrees == "unreadable":
        state.write_text("")
    elif worktrees != "absent":
        state.mkdir()
    if worktrees == "unbound":
        (state / "issue-7").mkdir()
        (state / "issue-7/dispatch.json").write_text("{truncated")
    result = subprocess.run(
        ["bash", "-c", f'set -uo pipefail; . "{LADDER}/lib.sh"; ladder_engines "{LADDER.parent}" "{tmp_path}"'],
        text=True, capture_output=True, timeout=20)
    if held is None:
        assert result.returncode != 0 and not result.stdout
    else:
        assert result.returncode == 0, result.stderr
        assert held in result.stdout if held else not result.stdout.strip()


@pytest.mark.parametrize("stage", [
    "l0-static.sh", "l1-install-smoke.sh", "l2-stubbed-tick.sh", "l3-real-engines.sh", "l4-upgrade.sh",
    "second-account.sh",
])
def test_stage_stops_before_any_effect_without_a_usable_workspace(tmp_path, stage):
    root = str(LADDER.parent)
    args = {"l0-static.sh": [], "l2-stubbed-tick.sh": ["claude", "test-owner/target", root],
            "l3-real-engines.sh": ["a", "test-owner/target", root],
            "second-account.sh": ["test-owner/target", "1", root]}.get(stage, ["test-owner/plugin"])
    bins, calls = tmp_path / "bin", tmp_path / "calls"
    bins.mkdir()
    real_git = shutil.which("git")
    for name in ("claude", "codex", "gh", "git"):
        # L0 reads its own checkout before it needs the workspace.
        allowed = f'''[ "$3" = rev-parse ] && exec {real_git} "$@"\n''' if name == "git" else ""
        (bins / name).write_text(f'''#!/bin/sh\n{allowed}echo "{name} $*" >>"{calls}"\nexit 1\n''')
        (bins / name).chmod(0o755)
    readonly, occupied, partial = tmp_path / "readonly", tmp_path / "occupied", tmp_path / "partial"
    readonly.mkdir(mode=0o500)
    occupied.write_text("")
    workspaces = [None, "", "relative/scratch", str(tmp_path / "release:2026"), str(occupied), str(occupied / "below")]
    if os.geteuid() != 0:
        workspaces += [str(readonly), str(readonly / "below")]
        if stage == "l3-real-engines.sh":
            # The run directory works, but the shared config directory does not.
            (partial / "l3-operator").mkdir(parents=True)
            (partial / "l3-operator").chmod(0o500)
            workspaces.append(str(partial))
    for workspace in workspaces:
        env = {**os.environ, "PATH": f"{bins}:{os.environ['PATH']}", "PYTHON": sys.executable}
        env.pop("LADDER_WORK", None)
        if workspace is not None:
            env["LADDER_WORK"] = workspace
        result = subprocess.run(["bash", str(LADDER / stage), *args], cwd=tmp_path, env=env,
                                text=True, capture_output=True, timeout=10)
        assert result.returncode == 2, f"{workspace}: {result.stdout}{result.stderr}"
        assert "ladder: " in result.stderr and not calls.exists(), f"{workspace}: {result.stderr}"
    assert not (tmp_path / "relative").exists() and not (tmp_path / "release:2026").exists()


@pytest.mark.parametrize("failure", [
    None, "cli-exit", "missing-completion", "failed-read", "queued", "title-only-session",
])
def test_install_smoke_uses_the_session_gate(upgrade, failure):
    work, env = upgrade
    events = dashboard_run(work, "0.1.0")
    if failure == "cli-exit":
        env["SESSION_EXIT"] = "1"
    elif failure == "missing-completion":
        events.pop()
    elif failure == "failed-read":
        env["DASHBOARD_FAULT"] = "unavailable"
    elif failure == "queued":
        env["DASHBOARD_ITEMS"] = QUEUED
    elif failure == "title-only-session":
        events[1]["message"]["content"][0]["content"] = "PR PIPELINE  ·  now  ·  repo a/b"
    write_jsonl(work / "transcript.jsonl", events)
    (work / "l1-install").write_text("/earlier/install\n/earlier/source\n")
    result = run_install(env)
    assert result.returncode == (1 if failure else 0), result.stdout + result.stderr
    rendered = "PASS  dashboard rendered both queues, and they are empty" in result.stdout
    assert rendered == (failure not in ("failed-read", "queued"))
    # The later stages accept only the install recorded here.
    recorded = (work / "l1-install").read_text().splitlines()
    if failure:
        assert not recorded
    else:
        installed, source = recorded
        assert installed == str(work / "plugins/cache/pr-pipeline/0.1.0")
        assert git("-C", source, "rev-parse", "HEAD^{tree}", env=env).stdout == (work / "candidate-tree").read_text()


def test_install_smoke_rejects_other_code_at_the_same_version(upgrade):
    """The accepting control is the case above without a failure."""
    work, env = upgrade
    write_jsonl(work / "transcript.jsonl", dashboard_run(work, "0.1.0"))
    # The cache holds an earlier candidate that has the same version.
    (work / "plugins/cache/pr-pipeline/0.1.0/skills/status/status.sh").write_text("echo earlier\n")
    stale = run_install(env)
    assert stale.returncode == 1, stale.stdout + stale.stderr
    assert "FAIL  the installed files are the candidate's" in stale.stdout and "status.sh" in stale.stdout
    # The session costs money, and it would run the wrong code.
    assert not (work / "l1-session.jsonl").exists()
    other = run_install(env, "fixture/previous")
    assert other.returncode == 2 and "does not hold the candidate" in other.stderr, other.stdout + other.stderr


@pytest.mark.parametrize("section", [
    "PIPELINE STATE (open PRs", "PIPELINE STATE (open issues", "HANDED-OFF ISSUES", "SKILLS",
])
@pytest.mark.parametrize("damage", ["missing", "truncated"])
def test_dashboard_gate_needs_every_rendered_section(tmp_path, section, damage):
    lines = dashboard().splitlines(keepends=True)
    at = next(i for i, line in enumerate(lines) if line.startswith(section))
    kept = lines[:at] if damage == "truncated" else lines[:at] + lines[at + 1:]
    result = check_dashboard(tmp_path, "".join(kept))
    assert result.returncode == 1 and section.split(" (")[0] in result.stdout, result.stdout


@pytest.mark.parametrize(("env", "reason"), [
    ({}, ""), ({"DASHBOARD_FAULT": "unavailable"}, "unavailable"), ({"DASHBOARD_ITEMS": None}, "ai:available"),
])
def test_dashboard_gate_accepts_only_a_genuinely_empty_queue(tmp_path, env, reason):
    env = {name: value or QUEUED for name, value in env.items()}
    result = check_dashboard(tmp_path, dashboard(**env))
    assert result.returncode == (1 if reason else 0), result.stdout
    assert reason in result.stdout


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


MANIFESTS = (".claude-plugin/plugin.json", "plugin.json")
CONFIG = """[operator]
login = "test-owner"

[repos."test-owner/target"]
permission_mode = "dontAsk"
"""


QUEUED = json.dumps([[{"number": 4, "title": "queued", "labels": [{"name": "ai:available"}]}]])


@functools.lru_cache(maxsize=None)
def dashboard(**env):
    """The output of the shipped dashboard for a repository with these items."""
    with tempfile.TemporaryDirectory() as name:
        project = Path(name)
        executable(project / "gh", """
import os, sys
if os.environ.get("DASHBOARD_FAULT") or "issues?state=open" not in " ".join(sys.argv):
    sys.exit("HTTP 502")
print(os.environ.get("DASHBOARD_ITEMS", "[[]]"))
""")
        env = {**os.environ, "PATH": f"{project}:{os.environ['PATH']}", **env}
        git("init", "-q", str(project), env=env)
        git("-C", str(project), "remote", "add", "origin", "https://github.com/octocat/Hello-World.git", env=env)
        done = subprocess.run(["bash", str(LADDER.parent / "skills/status/status.sh")], cwd=project, env=env,
                              text=True, capture_output=True, timeout=30)
    assert done.stdout.startswith("PR PIPELINE"), done.stdout + done.stderr
    return done.stdout


def check_dashboard(tmp_path, output):
    saved = tmp_path / "dashboard.txt"
    saved.write_text(output)
    return subprocess.run([sys.executable, str(LADDER / "dashboard.py"), str(saved)],
                          text=True, capture_output=True, timeout=10)


def run_install(env, source="fixture/plugin"):
    return subprocess.run(["bash", str(LADDER / "l1-install-smoke.sh"), source],
                          env=env, text=True, capture_output=True, timeout=30)


def run_upgrade(env, *targets):
    return subprocess.run(
        ["bash", str(LADDER / "l4-upgrade.sh"), "fixture/plugin", *targets],
        env=env, text=True, capture_output=True, timeout=20,
    )


def history(remote):
    return subprocess.run(["git", "-C", str(remote), "rev-list", "--all"],
                          check=True, capture_output=True, text=True).stdout.split()


def dashboard_run(work, version):
    root = work / "plugins/cache/pr-pipeline" / version
    return transcript("Bash", {"command": f"bash {root}/skills/status/status.sh"})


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
             "content": dashboard()},
        ]}},
        {"type": "result", "subtype": "success", "is_error": False},
    ]
