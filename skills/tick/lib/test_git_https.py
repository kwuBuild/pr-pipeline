"""Exercise HTTPS and SSH through the installed tick entry point and real Git."""

import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

import tick
from test_review_reports import (  # noqa: F401
    REPORT_GH_SHIM, install_reviewer_shim, report, wait_for_artifact,
)
from test_smoke_loop import ENGINE_SHIM, GH_SHIM, cadence_lines, make_loop_repo, wait_for, write_peer


@pytest.fixture
def https_repo(tmp_path, monkeypatch):
    repo, env = make_loop_repo(tmp_path)
    monkeypatch.setenv("PIPELINE_REPO", env["PIPELINE_REPO"])
    env["LOOP_TEST_STAGE"] = "implement"
    (repo / "label").write_text("ai:available")
    git = env["LOOP_TEST_GIT"]
    subprocess.run([git, "remote", "set-url", "origin", "git@github.com:example/loop.git"],
                   cwd=repo, check=True)
    helpers = tmp_path / "helpers"
    helpers.mkdir()
    env.update(GIT_EXEC_PATH=str(helpers), GIT_ALLOW_PROTOCOL="https")
    helper = helpers / "git-remote-https"
    helper.write_text(
        '#!/bin/sh\n'
        'echo "$2" >> "$LOOP_TEST_ROOT/transport"\n'
        'echo private-diagnostic >&2\nexit 1\n'
    )
    helper.chmod(0o755)
    return repo, env


@pytest.mark.real_target
def test_https_repo_uses_the_child_target_despite_an_inherited_override(monkeypatch, request):
    monkeypatch.setenv("PIPELINE_REPO", "operator/project")
    repo, env = request.getfixturevalue("https_repo")
    assert tick.resolve_target(repo).repo == env["PIPELINE_REPO"] == "example/loop"
    assert os.environ["PIPELINE_REPO"] == env["PIPELINE_REPO"]


def test_https_refusal_stops_loop_before_dispatch(https_repo):
    repo, env = https_repo
    (Path(env["PATH"].split(os.pathsep)[0]) / "git").unlink()
    result = run_tick(repo, env, "--loop", "--only", "#7")
    assert result.returncode == 3, result.stderr
    assert "HTTPS" in result.stderr and "private-diagnostic" not in result.stderr
    assert (repo / "transport").read_text().splitlines() == ["https://github.com/example/loop.git"]
    assert (repo / "label").read_text() == "ai:available"
    assert not (repo / "calls.jsonl").exists()
    assert not (repo / "engine-started").exists()
    assert not (repo / ".claude/worktrees/.tick-state/loop.json").exists()
    assert "private-diagnostic" not in "".join(
        path.read_text() for path in (repo / ".claude/worktrees/.tick-log").glob("*.jsonl")
    )


@pytest.mark.parametrize("has_head", [True, False])
def test_startup_requires_exact_head_when_a_tag_also_matches(https_repo, has_head):
    repo, env = https_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:ready-for-human")
    server = local_transport(repo, env)
    git = env["LOOP_TEST_GIT"]
    subprocess.run([git, "update-ref", "refs/tags/HEAD", env["LOOP_TEST_SHA"]], cwd=server, check=True)
    if not has_head:
        subprocess.run([git, "symbolic-ref", "HEAD", "refs/heads/missing"], cwd=server, check=True)

    result = run_tick(repo, env, "--loop", "pr:7")
    if has_head:
        assert result.returncode == 0, result.stderr
        assert "ai:ready-for-human" in result.stderr
    else:
        assert result.returncode == 3, result.stderr
        assert "Git access check failed" in result.stderr
        assert not (repo / "calls.jsonl").exists()
        assert not (repo / "engine-started").exists()


@pytest.mark.parametrize("url", [
    "ssh://git@github.com:22/example/loop.git",
    "ssh://git@github.com/example/loop",
    "https://github.com/example/loop.git",
    "git://github.com/example/loop.git",
])
def test_https_check_uses_selected_remote_in_linked_checkout(https_repo, url):
    repo, env = https_repo
    env["LOOP_TEST_STAGE"] = "fix"
    local_transport(repo, env)
    git = env["LOOP_TEST_GIT"]
    linked = repo.parent / "linked"
    for args in (["remote", "set-url", "origin", url], ["remote", "rename", "origin", "upstream"],
                 ["remote", "add", "origin", "git@github.com:other/project"],
                 ["worktree", "add", "--detach", str(linked)]):
        subprocess.run([git, *args], cwd=repo, capture_output=True, check=True)
    (repo / "label").write_text("ai:ready-for-human")
    result = run_tick(linked, env, "pr:7", "--loop")
    assert result.returncode == 0, result.stderr
    # The startup probe, base fetch and final ref check all use the selected remote.
    assert (repo / "transport").read_text().splitlines() == [
        "https://github.com/example/loop" + (".git" if url.endswith(".git") else "")
    ] * 3


@pytest.mark.parametrize("rewrite", ["insteadOf", "pushInsteadOf"])
def test_default_https_overrides_same_repo_ssh_prefix(https_repo, rewrite):
    repo, env = https_repo
    git = env["LOOP_TEST_GIT"]
    for args in (["remote", "set-url", "origin", "https://github.com/example/loop.git"],
                 ["config", f"url.git@github.com:.{rewrite}", "https://github.com/"]):
        subprocess.run([git, *args], cwd=repo, check=True)
    local_transport(repo, env)
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:ready-for-human")
    result = run_tick(repo, env, "pr:7")
    assert result.returncode == 0, result.stderr
    assert (repo / "transport").read_text().splitlines() == ["https://github.com/example/loop.git"] * 3
    assert subprocess.check_output([git, "remote", "get-url", "--push", "origin"],
                                   cwd=repo, text=True).strip() == "git@github.com:example/loop.git"


def test_https_does_not_repair_mismatched_push_target(https_repo):
    repo, env = https_repo
    subprocess.run([env["LOOP_TEST_GIT"], "remote", "set-url", "--push",
                    "origin", "git@github.com:other/project"], cwd=repo, check=True)
    result = run_tick(repo, env, "#7")
    assert result.returncode == 3
    assert "push destination" in result.stderr
    assert not (repo / "transport").exists()
    assert not (repo / "calls.jsonl").exists()


def test_invalid_transport_stops_before_git_or_github_access(https_repo):
    repo, env = https_repo
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write('git_transport="auto"\n')
    result = run_tick(repo, env, "#7")
    assert result.returncode == 3 and "git_transport" in result.stderr
    assert not (repo / "transport").exists()
    assert not (repo / "calls.jsonl").exists()


def test_loop_rechecks_when_operator_selects_ssh(https_repo):
    repo, env = https_repo
    local_transport(repo, env)  # Only HTTPS is available.
    (repo / "label").write_text("ai:blocked")
    log = repo / "loop.stderr"
    with log.open("w") as output:
        proc = subprocess.Popen(
            ["bash", str(Path(__file__).parents[1] / "tick.sh"), "--loop"],
            cwd=repo, env=env, stdout=output, stderr=output,
        )
        try:
            wait_for(lambda: cadence_lines(log), proc, log, timeout=60)
            before = (repo / "calls.jsonl").read_bytes()
            with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
                config.write('git_transport="ssh"\n')
            (repo / ".claude/worktrees/.tick-state/wake-request").touch()
            assert proc.wait(timeout=30) == 3, log.read_text()
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
    assert "SSH Git access check failed" in log.read_text()
    assert (repo / "calls.jsonl").read_bytes() == before
    assert (repo / "transport").read_text().splitlines() == ["https://github.com/example/loop.git"]


@pytest.mark.real_target
@pytest.mark.parametrize("missing", ["gh", "GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR", "XDG_CONFIG_HOME"])
def test_https_cannot_fall_back_to_other_credentials(https_repo, missing):
    repo, env = https_repo
    local_transport(repo, env)
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    ask = bin_dir / "askpass"
    ask.write_text('#!/bin/sh\ntouch "$LOOP_TEST_ROOT/asked"\necho unintended\n')
    ask.chmod(0o755)
    env["GIT_ASKPASS"] = str(ask)
    if missing == "gh":
        (bin_dir / "gh").write_text("#!/bin/sh\nexit 1\n")
    else:
        env[missing] = "private-operator-value"
    route = tick._GitTransport(tick.resolve_target(repo), "https")
    settings = route.settings(str(repo), env)
    assert "private-operator-value" not in str(settings)
    # The Git helper loses the selected account input. The fixture gh
    # would still succeed with the default account if Git invoked it.
    env.pop(missing, None)
    result = subprocess.run(
        ["git", "credential", "fill"], cwd=repo, env={**env, **settings},
        input="url=https://github.com/example/loop.git\n\n", text=True, capture_output=True,
    )
    assert result.returncode != 0
    assert not (repo / "asked").exists()


@pytest.mark.parametrize("source", ["GIT_SSH_COMMAND", "GIT_SSH", "core.sshCommand"])
def test_ssh_does_not_override_operator_identity(https_repo, source):
    repo, env = https_repo
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write('git_transport="ssh"\n')
    local_transport(repo, env)
    install_ssh(env)
    if source == "core.sshCommand":
        subprocess.run(["git", "config", source, "ssh -i private-key"], cwd=repo, check=True)
    else:
        env[source] = "private-key"
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:ready-for-human")
    result = run_tick(repo, env, "pr:7")
    assert result.returncode == 3 and "SSH" in result.stderr
    assert "private-key" not in result.stderr
    assert not (repo / "transport").exists()
    assert not (repo / "calls.jsonl").exists()


@pytest.mark.real_target
def test_ssh_without_selected_agent_cannot_use_a_different_key(https_repo):
    repo, env = https_repo
    local_transport(repo, env)
    install_ssh(env)
    route = tick._GitTransport(tick.resolve_target(repo), "ssh")
    settings = route.settings(str(repo), {**env, "SSH_AUTH_SOCK": "/private/agent.sock"})
    assert "/private/agent.sock" not in str(settings)
    result = subprocess.run(["git", "ls-remote", "origin", "HEAD"], cwd=repo,
                            capture_output=True, env={**env, **settings})
    assert result.returncode != 0
    assert not (repo / "transport").exists()


def test_https_review_dispatch_and_harvest(https_repo, report):
    repo, env = https_repo
    env["LOOP_TEST_STAGE"] = "review"
    (repo / "label").write_text("ai:implemented")
    (repo / "reports.json").write_text("[]")
    install_reviewer_shim(repo, env, dict(report, verdict="ready_for_human", findings=[]))
    server = local_transport(repo, env)
    subprocess.run([env["LOOP_TEST_GIT"], "update-ref", "refs/pull/7/head", "main"],
                   cwd=server, check=True)
    result = run_tick(repo, env, "--loop", "pr:7")
    assert result.returncode == 0, result.stderr
    assert (repo / "label").read_text() == "ai:ready-for-human", result.stderr
    assert "shell_environment_policy.set" not in (repo / "reviewer-argv.json").read_text()
    # Probe, two dispatch fetches, harvest fetch, tip checks before comment
    # and label edit, ready PR refresh and final ref check.
    assert (repo / "transport").read_text().splitlines() == [
        "https://github.com/example/loop.git"
    ] * 8


@pytest.mark.real_gh_helper
@pytest.mark.real_target
@pytest.mark.parametrize("stage,engine,transport", [
    ("implement", "codex", "https"), ("fix", "claude", "https"),
    ("implement", "codex", "ssh"),
])
def test_fetch_and_controller_publication(https_repo, monkeypatch, stage, engine, transport):
    repo, env = https_repo
    env.update(LOOP_TEST_STAGE=stage, LOOP_TEST_ENGINE=engine)
    server = local_transport(repo, env)
    if transport == "ssh":
        env["SSH_AUTH_SOCK"] = "/fixture/agent.sock"
        with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
            config.write('git_transport="ssh"\n')
        subprocess.run([env["LOOP_TEST_GIT"], "remote", "set-url", "origin",
                        "https://github.com/example/loop.git"], cwd=repo, check=True)
        install_ssh(env)
    else:
        env["GH_TOKEN"] = "fixture-not-a-credential"
        if engine == "codex":
            env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="fixture.private",
                       GIT_CONFIG_VALUE_0="not-for-command-lines")
    branch = "agent/issue-7" if stage == "implement" else "fix"
    if stage == "fix":
        (repo / "label").write_text("ai:changes-requested")
    executable = Path(env["PATH"].split(os.pathsep)[0]) / engine
    executable.write_text(f"#!{sys.executable}\n" + ENGINE_SHIM.replace(
        '(root / "engine-started").touch()', '''
(root / "writer.tmp").write_text(json.dumps({
    "prompt": sys.stdin.read(), "argv": sys.argv,
    "transport": [key for key in ("GIT_SSH_COMMAND", "GIT_ASKPASS") if key in os.environ],
}))
(root / "writer.tmp").replace(root / "writer.json")
'''))
    (repo / "engine-exit").touch()
    before = (repo / ".git/config").read_bytes()
    result = run_tick(repo, env, "--impl-engine", engine, "--fix-engine", engine,
                      "#7" if stage == "implement" else "pr:7")
    assert result.returncode == 0, result.stderr
    wait_for_artifact(repo / "writer.json")
    writer = json.loads((repo / "writer.json").read_text())
    root = repo / ".claude/worktrees"
    work = root / ("issue-7" if stage == "implement" else "pr-7")
    marker = json.loads((work / "dispatch.json").read_text())
    # Feed the exact dispatched local commit to harvest's publisher. A wrong
    # protocol is disabled by GIT_ALLOW_PROTOCOL, even for the branch reads.
    (work / "feature").write_text("new")
    git = env["LOOP_TEST_GIT"]
    subprocess.run([git, "add", "feature"], cwd=work, env=env, check=True)
    subprocess.run([git, "commit", "-qm", "feat: feature\n\nWhat:\n- Add feature.\n\nWhy:\n- Needed."],
                   cwd=work, env=env, check=True)
    candidate = subprocess.check_output([git, "rev-parse", "HEAD"], cwd=work, text=True).strip()
    monkeypatch.chdir(repo)
    with patch.dict(os.environ, env, clear=True):
        target = tick.resolve_target(repo)
        monkeypatch.setattr(tick, "TRUSTED_HEAD_REPO", target.repo)
        monkeypatch.setattr(tick, "_checked_git", tick._GitTransport(target, transport))
        tick.writer_publication(str(root), str(work), marker).publish(candidate)
    assert "Do not push" in writer["prompt"]
    assert not writer["transport"]
    for value in ("shell_environment_policy.set", "fixture-not-a-credential", "/fixture/agent.sock",
                  "not-for-command-lines"):
        assert value not in str(writer["argv"])
    calls = (repo / "transport").read_text().splitlines()
    if transport == "ssh":
        assert calls == ["git-upload-pack"] * 3 + ["git-receive-pack", "git-upload-pack"]
    else:
        assert len(calls) >= 5 and set(calls) == {"https://github.com/example/loop.git"}
    remote = subprocess.check_output([env["LOOP_TEST_GIT"], "rev-parse", branch], cwd=server)
    assert remote.decode().strip() == candidate
    assert remote.decode().strip() != env["LOOP_TEST_SHA"]
    assert (repo / ".git/config").read_bytes() == before


# --- Helpers ---


def local_transport(repo, env):
    """Keep Git's real routing, credential lookup, worktrees and branch updates."""
    git = env["LOOP_TEST_GIT"]
    server = repo.parent / "server.git"
    subprocess.run([git, "init", "--bare", "-b", "main", str(server)], check=True, capture_output=True)
    subprocess.run([git, "push", str(server), "main", "main:fix"], cwd=repo, check=True, capture_output=True)
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    (bin_dir / "git").unlink()  # Real Git for the probe, fetches and pushes.
    write_peer(bin_dir / "gh", '''
import sys
if sys.argv[1:3] == ["auth", "git-credential"]:
    print("username=fixture")
    print("password=fixture")
    sys.exit(0)
''' + (REPORT_GH_SHIM if env["LOOP_TEST_STAGE"] == "review" else "") + GH_SHIM)
    exec_dir = Path(subprocess.check_output([git, "--exec-path"], text=True).strip())
    env.update(SERVER=str(server), REMOTE_EXT=str(exec_dir / "git-remote-ext"))
    if env.get("LOOP_TEST_ENGINE") != "codex":
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="fixture.keep", GIT_CONFIG_VALUE_0="yes")
    (Path(env["GIT_EXEC_PATH"]) / "git-remote-https").write_text('''#!/bin/sh
set -eu
test "$GIT_TERMINAL_PROMPT" = 0
if [ "${LOOP_TEST_ENGINE:-}" != codex ]; then test "$(git config fixture.keep)" = yes; fi
printf 'url=%s\\n\\n' "$2" | git credential fill | grep -qx 'username=fixture'
echo "$2" >> "$LOOP_TEST_ROOT/transport"
exec "$REMOTE_EXT" "$1" "git %s $SERVER"
''')
    return server


def install_ssh(env):
    env.update(GIT_ALLOW_PROTOCOL="ssh", GIT_SSH_VARIANT="ssh")
    ssh = Path(env["PATH"].split(os.pathsep)[0]) / "ssh"
    ssh.write_text(f"#!{sys.executable}\n" + '''
import os, shlex, sys
assert "BatchMode=yes" in sys.argv
assert sys.argv[-2] == "git@github.com"
assert os.environ["GIT_TERMINAL_PROMPT"] == "0"
assert "gh auth git-credential" not in str(os.environ)
command, path = shlex.split(sys.argv[-1])
assert path.lstrip("/") == "example/loop.git"
assert command in ("git-upload-pack", "git-receive-pack")
with open(os.environ["LOOP_TEST_ROOT"] + "/transport", "a") as log:
    print(command, file=log)
os.execlp(command, command, os.environ["SERVER"])
''')
    ssh.chmod(0o755)


def run_tick(repo, env, *args):
    return subprocess.run(
        ["bash", str(Path(__file__).parents[1] / "tick.sh"), *args],
        env=env, cwd=repo, capture_output=True, text=True, timeout=60,
    )
