"""Process proof for worker_access: real tick.sh and launchers, offline shims."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from test_discussion_context import source
from test_fixer_context import context_repo, issue_ref, write_context  # noqa: F401
from test_launch_discussion import CONSUMING_ENGINE, await_proof, discussion_repo  # noqa: F401
from test_smoke_loop import loop_repo  # noqa: F401

LABELS = {"review": "ai:implemented", "fix": "ai:changes-requested", "implement": "ai:available"}

# A PR target admits both PR stages. Evidence for each keeps the startup gate
# open, so a later hold is the only cause of a blocked result.
TARGET_STAGES = {"review": ("review", "fix"), "fix": ("review", "fix"), "implement": ("implement",)}


@pytest.fixture(scope="module")
def native_engine(tmp_path_factory):
    """Embed the existing offline engine in a native executable for both CLIs."""
    binary = tmp_path_factory.mktemp("native") / "engine"
    script = "import sys; sys.argv.pop(0)\n" + CONSUMING_ENGINE
    source = f"""
#include <unistd.h>
#include <string.h>
int main(int argc, char **argv) {{
    char *command[argc + 4];
    command[0] = {json.dumps(sys.executable)};
    command[1] = "-c";
    command[2] = {json.dumps(script)};
    memcpy(command + 3, argv, (argc + 1) * sizeof(*argv));
    execv(command[0], command);
    return 1;
}}
"""
    subprocess.run(["cc", "-x", "c", "-", "-o", binary], input=source, text=True, check=True)
    return binary


@pytest.fixture
def access_repo(discussion_repo, native_engine):  # noqa: F811
    repo, env = discussion_repo
    for name in ("claude", "codex"):
        shutil.copy(native_engine, Path(env["PATH"].split(os.pathsep)[0]) / name)
    body = "## Summary\nCloses #7"
    write_context(repo, body, [issue_ref("example/loop", 7)],
                  {"example/loop#7": {"title": "Contract", "body": "Requirements"}})
    data = json.loads((repo / "context.json").read_text())
    data["discussion"] = {"PR": {"comments": [[
        source("C1", body="Operator clarification"),
        dict(source("C2", body="EXCLUDED-outsider"), author={"login": "outsider"}),
    ]]}}
    (repo / "context.json").write_text(json.dumps(data))
    env["GH_TOKEN"] = "inert"
    return repo, env


@pytest.mark.parametrize("stage", ["review", "fix"])
def test_isolation_without_evidence_launches_nothing(access_repo, stage):
    repo, env = access_repo
    isolate(env)
    result = launch(repo, env, stage)
    assert not (repo / ".claude/worktrees/pr-7").exists()
    assert (repo / "label").read_text() == LABELS[stage]
    assert "no access evidence" in result.stderr and "setup.sh access" in result.stderr
    assert result.returncode == 2
    assert "dispatch blocked: worker isolation unproven" in result.stderr
    [row] = log_rows(repo, "worker_access_blocked")
    assert "no access evidence" in row["reason"]


@pytest.mark.parametrize("stage", ["review", "fix"])
def test_current_evidence_launches_the_bounded_worker_until_it_is_stale(access_repo, stage):
    repo, env = access_repo
    isolate(env)
    record_evidence(repo, env, stage)
    launch(repo, env, stage)
    proof = await_proof(repo / ".claude/worktrees/pr-7")
    assert proof["error"] == ""
    assert [c["body"] for c in proof["context"]["pr"]["comments"]] == ["Operator clarification"]
    assert proof["github_env"] == []
    if stage == "fix":
        assert {"--restricted", "--strict-mcp-config"} <= set(proof["argv"])
        assert "Worker access policy" in proof["prompt"]
    else:
        assert 'web_search="disabled"' in proof["argv"]
        assert 'approval_policy="never"' in proof["argv"]
    assert "isolated" in log_rows(repo, "worker_access")[-1]["reason"]

    binary = Path(env["PATH"].split(os.pathsep)[0]) / ("codex" if stage == "review" else "claude")
    with binary.open("ab") as handle:
        handle.write(b"upgrade")
    reset(repo, env)
    result = launch(repo, env, stage)
    assert "stale" in result.stderr
    assert not (repo / ".claude/worktrees/pr-7").exists()


@pytest.mark.parametrize(("stage", "entry"), [("review", "../tools"), ("fix", "../tools"),
                                              ("implement", "")])
def test_isolated_launch_rejects_cwd_dependent_path(access_repo, stage, entry):
    repo, env = access_repo
    isolate(env)
    record_evidence(repo, env, *TARGET_STAGES[stage])
    # ../tools is absent from the controller checkout's parent, but resolves
    # to this directory when either wrapper starts in its assigned worktree.
    tools = repo / ".claude/worktrees/tools"
    tools.mkdir(parents=True, exist_ok=True)
    for binary in ("claude", "codex", "bwrap", "socat"):
        candidate = tools / binary
        candidate.write_text("#!/bin/sh\nexit 1\n")
        candidate.chmod(0o755)
    env["PATH"] = entry + os.pathsep + env["PATH"]
    result = launch(repo, env, stage)
    assert "PATH" in result.stderr
    assert_held(repo, result, stage, number=None)


def test_changed_grant_makes_evidence_stale(access_repo):
    repo, env = access_repo
    isolate(env)
    record_evidence(repo, env, "fix")
    config = Path(env["PR_PIPELINE_CONFIG"])
    text, count = re.subn(r"verify_tools ?=.*", 'verify_tools=["curl *"]', config.read_text())
    assert count == 1
    config.write_text(text)
    assert "stale" in launch(repo, env, "fix").stderr
    assert not (repo / ".claude/worktrees/pr-7").exists()


@pytest.mark.parametrize(("stage", "args", "extra"), [
    ("fix", ("--fix-engine", "codex"), {}),
    ("review", (), {"PR_PIPELINE_REVIEW_AUTO_APPROVAL": "1"}),
])
def test_routes_that_can_leave_the_sandbox_are_refused(access_repo, stage, args, extra):
    repo, env = access_repo
    isolate(env)
    env.update(extra)
    result = launch(repo, env, stage, args)
    assert "shell_network is unavailable" in result.stderr
    assert not (repo / ".claude/worktrees/pr-7").exists()


@pytest.mark.parametrize("stage", ["review", "implement", "fix"])
@pytest.mark.parametrize("change", ["removed", "malformed", "downgraded"])
def test_configuration_change_after_admission_cannot_remove_isolation(access_repo, stage, change):
    """Each role keeps the requirement its tick admitted it under."""
    repo, env = access_repo
    isolate(env)
    record_evidence(repo, env, *TARGET_STAGES[stage])
    config = Path(env["PR_PIPELINE_CONFIG"])
    change_during_tick(repo, env, "admitted", config, {
        "removed": None, "malformed": "[operator\n",
        "downgraded": config.read_text().replace('"isolated"', '"report"'),
    }[change])
    result = launch(repo, env, stage)
    assert "isolated: current probe evidence" in log_rows(repo, "worker_access")[0]["reason"]
    assert_held(repo, result, stage)


@pytest.mark.parametrize("stage", ["review", "implement", "fix"])
def test_binary_change_during_preparation_holds_the_launch(access_repo, stage):
    repo, env = access_repo
    isolate(env)
    record_evidence(repo, env, *TARGET_STAGES[stage])
    binary = Path(env["PATH"].split(os.pathsep)[0]) / ("codex" if stage == "review" else "claude")
    # Preparation of the checkout is after the startup gate for every role, and
    # after the reviewer's own first check.
    change_during_tick(repo, env, "worktree", binary, "upgrade")
    result = launch(repo, env, stage)
    assert "stale" in result.stderr
    assert_held(repo, result, stage)


@pytest.mark.parametrize("helper", ["codex-resources/bwrap", "bin/codex-code-mode-host"])
def test_native_codex_helper_change_holds_review(access_repo, helper):
    repo, env = access_repo
    isolate(env)
    tools = Path(env["PATH"].split(os.pathsep)[0])
    package = tools.parent / "package"
    (package / "bin").mkdir(parents=True)
    (tools / "codex").rename(package / "bin/codex")
    (tools / "codex").symlink_to(package / "bin/codex")
    component = package / helper
    component.parent.mkdir(exist_ok=True)
    shutil.copy(sys.executable, component)
    if helper == "codex-resources/bwrap":
        # Keep the system bwrap out of both the evidence and the launch.
        for name in ("bash", "dirname", "paste", "sed", "tr"):
            (tools / name).symlink_to(shutil.which(name))
        env["PATH"] = str(tools)
        assert shutil.which("bwrap", path=env["PATH"]) is None
    record_evidence(repo, env, *TARGET_STAGES["review"])
    if helper == "codex-resources/bwrap":
        with component.open("ab") as binary:
            binary.write(b"upgrade")
        number = None
    else:
        change_during_tick(repo, env, "worktree", component, "upgrade")
        number = 7
    result = launch(repo, env, "review")
    assert "stale" in result.stderr, result.stderr
    assert_held(repo, result, "review", number=number)


def test_reviewer_access_check_is_the_last_step_before_launch(access_repo):
    """The final PR check calls GitHub, which leaves time for an upgrade."""
    repo, env = access_repo
    isolate(env)
    record_evidence(repo, env, *TARGET_STAGES["review"])
    change_during_tick(repo, env, "final", Path(env["PATH"].split(os.pathsep)[0]) / "codex", "upgrade")
    result = launch(repo, env, "review")
    assert "stale" in result.stderr
    assert_held(repo, result, "review")


def test_managed_policy_delivered_during_preparation_holds_the_launch(access_repo):
    repo, env = access_repo
    isolate(env)
    record_evidence(repo, env, *TARGET_STAGES["fix"])
    policy = Path(env["HOME"]) / ".claude/remote-settings.json"
    policy.parent.mkdir(exist_ok=True)
    change_during_tick(repo, env, "worktree", policy,
                       '{"sandbox": {"excludedCommands": ["gh *"]}}')
    result = launch(repo, env, "fix")
    assert "managed policy" in result.stderr
    assert_held(repo, result, "fix")


def test_reviewer_launches_the_model_it_verified(access_repo):
    repo, env = access_repo
    isolate(env)
    codex_config = Path(env["HOME"]) / ".codex/config.toml"
    codex_config.parent.mkdir()
    codex_config.write_text('model = "probed-model"\n')
    record_evidence(repo, env, "review")
    change_during_tick(repo, env, "worktree", codex_config, 'model = "unprobed-model"\n')
    launch(repo, env, "review")
    argv = await_proof(repo / ".claude/worktrees/pr-7")["argv"]
    assert "unprobed-model" in codex_config.read_text()
    assert argv[argv.index("--model") + 1] == "probed-model"


def test_another_provider_with_the_same_model_needs_its_own_evidence(access_repo):
    repo, env = access_repo
    env["DEEPSEEK_API_KEY"] = "inert"
    isolate(env)
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write('fix_model="shared-model"\n')
    record_evidence(repo, env, "fix")
    result = launch(repo, env, "fix", ("--fix-engine", "claude-ds"))
    assert "covers the claude route, not claude-ds" in result.stderr
    assert_held(repo, result, "fix", number=None)
    result = launch(repo, {**env, "ANTHROPIC_BASE_URL": "https://gateway.invalid"}, "fix")
    assert "stale" in result.stderr
    assert_held(repo, result, "fix", number=None)
    # The other provider launches as soon as evidence covers it.
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write('fix_engine="claude-ds"\n')
    record_evidence(repo, env, "fix")
    launch(repo, env, "fix")
    assert await_proof(repo / ".claude/worktrees/pr-7")["error"] == ""


def test_default_launch_is_unchanged_and_not_reported_as_isolated(access_repo):
    repo, env = access_repo
    launch(repo, env, "fix")
    proof = await_proof(repo / ".claude/worktrees/pr-7")
    assert "--restricted" not in proof["argv"]
    assert proof["github_env"] == ["GH_TOKEN"]
    [row] = log_rows(repo, "worker_access")
    assert row["reason"].startswith("not isolated")


# --- Helpers ---


def isolate(env):
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write('worker_access="isolated"\n')


def change_during_tick(repo, env, moment, path, text):
    """Replace or remove ``path`` at one point inside the next tick.

    ``admitted`` is the first external command after the access gate logged its
    result. ``worktree`` is the creation of the worker's checkout. ``final`` is
    the PR check that follows the reviewer's complete preparation.
    """
    plan = repo / "change.json"
    plan.write_text(json.dumps({"path": str(path), "text": text}))
    for name in ("gh", "git"):
        shim = Path(env["PATH"].split(os.pathsep)[0]) / name
        # Run first, then hand over. The original can be written in any language.
        original = shim.rename(shim.with_name(f"{name}-unchanged"))
        shim.write_text(f"""#!{sys.executable} -S
import json, os, sys
from pathlib import Path
plan = Path({str(plan)!r})
logs = Path({str(repo / ".claude/worktrees/.tick-log")!r}).glob("*.jsonl")
ready = ("worktree" in sys.argv and "add" in sys.argv if {moment!r} == "worktree"
         else {name!r} == "gh" and Path({str(repo / ".claude/worktrees/pr-7-scrub")!r}).exists()
         if {moment!r} == "final" else any("isolated: current probe" in log.read_text() for log in logs))
if ready and plan.exists():
    change = json.loads(plan.read_text())
    plan.unlink()
    target = Path(change["path"])
    if change["text"] is None:
        target.unlink()
    elif change["text"] == "upgrade":
        with target.open("ab") as binary:
            binary.write(b"upgrade")
    else:
        target.write_text(change["text"])
os.execv({str(original)!r}, [{str(original)!r}, *sys.argv[1:]])
""")
        shim.chmod(0o755)


def assert_held(repo, result, stage, number=7):
    """A hold starts no engine, keeps the label and is visible to the operator."""
    assert not (repo / "change.json").exists(), "the change was not applied"
    item = "issue-7" if stage == "implement" else "pr-7"
    assert not (repo / ".claude/worktrees" / item).exists()
    assert not (repo / ".claude/worktrees" / f"{item}-scrub").exists()
    assert (repo / "label").read_text() == LABELS[stage]
    assert log_rows(repo, "worker_access_blocked")[-1]["pr"] == number
    assert not log_rows(repo, "launch")
    assert result.returncode == 2, result.stderr
    assert "dispatch blocked: worker isolation unproven" in result.stderr


def launch(repo, env, stage, args=()):
    env["LOOP_TEST_STAGE"] = stage
    (repo / "label").write_text(LABELS[stage])
    return subprocess.run(
        ["bash", str(Path(__file__).parents[1] / "tick.sh"),
         "#7" if stage == "implement" else "pr:7", *args],
        cwd=repo, env=env, capture_output=True, text=True, timeout=90)


def reset(repo, env):
    """Remove only this fixture's finished run."""
    subprocess.run([env["LOOP_TEST_GIT"], "worktree", "remove", "--force",
                    str(repo / ".claude/worktrees/pr-7")], cwd=repo, check=True, capture_output=True)


def record_evidence(repo, env, *stages):
    """Store passing evidence for the exact launches that production composes."""
    script = """
import sys, pipeline, tick, worker_access as access
repo, *stages = sys.argv[1:]
config = pipeline.resolve_config(repo)
controls = {name: {"status": access.VERIFIED, "detail": ""} for name in access.REQUIRED_CONTROLS}
routes = {}
for stage in stages:
    argv, reason = tick.isolated_route(stage, config, config.permission_mode)
    assert not reason, reason
    provider = tick.isolated_provider(stage, config)
    routes[stage] = {"route": provider["route"], "controls": controls,
                     "fingerprint": access.fingerprint(argv, provider)}
access.save(repo, routes)
"""
    subprocess.run([sys.executable, "-c", script, "example/loop", *stages], cwd=repo, check=True,
                   env={**env, "PYTHONPATH": str(Path(__file__).parent)})


def log_rows(repo, action):
    return [row for path in sorted((repo / ".claude/worktrees/.tick-log").glob("*.jsonl"))
            for row in map(json.loads, path.read_text().splitlines()) if row.get("action") == action]
