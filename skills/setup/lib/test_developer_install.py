"""Run the developer installation against a real Git checkout in an isolated home.

Claude Code and Codex are replaced by stubs that only list plugins. Each host
finds the checkout through a link in its own skills folder, so these tests check
the folders and everything a user reaches through them. Loading by the real
hosts is outside this suite.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
INSTALLED = {"id": "pr-pipeline@pr-pipeline", "scope": "user", "enabled": True}


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A home with operator files, an unrelated target and a cloned checkout."""
    home = Path(os.environ["HOME"])
    upstream = tmp_path / "upstream"
    for folder in ("skills", ".claude-plugin"):
        shutil.copytree(ROOT / folder, upstream / folder,
                        ignore=shutil.ignore_patterns("__pycache__", "test_*", "fixtures"))
    git(upstream, "init", "-q", "-b", "main")
    commit(upstream, "first")
    checkout = tmp_path / "développer checkout"
    subprocess.run(["git", "clone", "-q", str(upstream), str(checkout)], check=True)
    target = tmp_path / "unrelated target"
    (target / ".claude/worktrees").mkdir(parents=True)
    (target / ".claude/worktrees/state.json").write_text("{}")
    for path, text in {
        ".claude/pr-pipeline/config.toml": "[operator]\nlogin = 'someone'\n",
        ".claude/skills/mine/SKILL.md": "mine",
        ".agents/skills/mine/SKILL.md": "mine",
    }.items():
        (home / path).parent.mkdir(parents=True, exist_ok=True)
        (home / path).write_text(text)
    commands = tmp_path / "commands"
    commands.mkdir()
    monkeypatch.setenv("PATH", f"{commands}{os.pathsep}{os.environ['PATH']}")
    this = SimpleNamespace(
        home=home, upstream=upstream, checkout=checkout, target=target, commands=commands,
        claude_link=home / ".claude/skills/pr-pipeline",
        codex_link=home / ".agents/skills/pr-pipeline",
        source_skills=[home / folder / "skills/pr-pipeline-source/SKILL.md"
                       for folder in (".claude", ".agents")],
        launcher=home / ".claude/pr-pipeline/bin/pr-pipeline",
    )
    list_plugins(this)
    return this


def test_one_install_gives_hosts_and_terminal_the_same_checkout(machine):
    result = developer(machine, "install")

    assert result.returncode == 0, result.stderr
    head = git(machine.checkout, "rev-parse", "HEAD")
    assert f"Source: {machine.checkout}\nCommit: {head}\n" in result.stdout
    for link in (machine.claude_link, machine.codex_link):
        assert link.resolve() == machine.checkout
        for skill in ("setup", "status", "tick"):
            assert (link / "skills" / skill / "SKILL.md").is_file()
    assert launch(machine, "version").stdout == f"Source: {machine.checkout}\nCommit: {head}\n"
    # Each command runs the checkout's script and keeps the target as its directory.
    for command, script in (("tick", "tick/tick.sh"), ("status", "status/status.sh")):
        (machine.checkout / "skills" / script).write_text('printf "%s|" "$0" "$PWD" "$@"\n')
        reached = launch(machine, command, "two words")
        assert reached.stdout == (
            f"{machine.checkout}/skills/{script}|{machine.target}|two words|"), reached.stderr
    assert launch(machine, "version").stdout.endswith(f"{head} with local changes\n")


def test_install_uses_the_selected_claude_configuration_folder(machine, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "other claude"))

    assert developer(machine, "install").returncode == 0
    assert (tmp_path / "other claude/skills/pr-pipeline").resolve() == machine.checkout
    assert not machine.claude_link.exists()


def test_git_update_moves_every_surface_without_a_version_change(machine):
    developer(machine, "install")
    manifest = machine.checkout / ".claude-plugin/plugin.json"
    before = manifest.read_bytes()
    for skill in ("setup", "status", "tick"):
        with (machine.upstream / "skills" / skill / "SKILL.md").open("a") as text:
            text.write("\nupdated instructions\n")
    head = commit(machine.upstream, "second")

    git(machine.checkout, "pull", "-q", "--ff-only")

    assert launch(machine, "version").stdout.endswith(f"Commit: {head}\n")
    for link in (machine.claude_link, machine.codex_link):
        for skill in ("setup", "status", "tick"):
            assert "updated instructions" in (link / "skills" / skill / "SKILL.md").read_text()
    assert manifest.read_bytes() == before


def test_each_host_keeps_a_skill_that_names_the_checkout_when_it_is_missing(machine):
    """Without it, a live session searched the disk and ran another copy."""
    developer(machine, "install")
    machine.checkout.rename(machine.checkout.with_name("moved"))

    for skill in machine.source_skills:
        _, header, body = skill.read_text().split("---\n")
        assert "name: pr-pipeline-source\n" in header
        assert all(name in header for name in ("setup", "status", "tick"))
        assert f"Checkout: {machine.checkout}\n" in body
        assert f'"{machine.launcher}" version' in body
        assert "Do not search for, install or run another copy" in body
    assert not machine.claude_link.exists() and not machine.codex_link.exists()


@pytest.mark.parametrize("command", ["version", "status", "tick"])
def test_missing_checkout_is_named_and_nothing_else_runs(machine, command):
    developer(machine, "install")
    machine.checkout.rename(machine.checkout.with_name("moved"))
    # A plugin that the hosts could offer must not become the fallback.
    list_plugins(machine, claude=[{**INSTALLED, "installPath": str(machine.upstream)}])

    result = launch(machine, command)

    assert result.returncode == 3
    assert result.stdout == ""
    assert f"checkout is missing: {machine.checkout}" in result.stderr


@pytest.mark.parametrize("case, message", [
    ("claude plugin", "claude plugin uninstall --scope user pr-pipeline@pr-pipeline"),
    ("disabled claude plugin", "claude plugin uninstall --scope user pr-pipeline@pr-pipeline"),
    ("project claude plugin", "claude plugin uninstall --scope project pr-pipeline@pr-pipeline (in /work/app)"),
    ("codex plugin", "codex plugin remove pr-pipeline@pr-pipeline"),
    ("unreadable claude list", "Could not read the Claude Code plugins"),
    ("unreadable codex list", "Could not read the Codex plugins"),
    ("other override", "PR_PIPELINE_HOME"),
    ("other claude skill", ".claude/skills/pr-pipeline already exists"),
    ("other codex link", ".agents/skills/pr-pipeline already exists"),
    ("other source skill", ".claude/skills/pr-pipeline-source already exists"),
    ("not a checkout", "not the root of a Git checkout"),
])
def test_install_refuses_a_conflict_before_it_writes(machine, monkeypatch, case, message):
    if case == "claude plugin":
        list_plugins(machine, claude=[INSTALLED])
    elif case == "disabled claude plugin":
        # Claude Code reserves the plugin name even while the plugin is off.
        list_plugins(machine, claude=[{**INSTALLED, "enabled": False}])
    elif case == "project claude plugin":
        list_plugins(machine, claude=[{**INSTALLED, "scope": "project", "projectPath": "/work/app"}])
    elif case == "codex plugin":
        list_plugins(machine, codex=[codex_plugin(enabled=True)])
    elif case == "unreadable claude list":
        list_plugins(machine, claude={"not": "a list"})
    elif case == "unreadable codex list":
        stub(machine.commands / "codex", "exit 7")
    elif case == "other override":
        monkeypatch.setenv("PR_PIPELINE_HOME", str(machine.upstream))
    elif case == "other claude skill":
        machine.claude_link.mkdir()
    elif case == "other codex link":
        machine.codex_link.symlink_to(machine.upstream)
    elif case == "other source skill":
        machine.source_skills[0].parent.mkdir()
        machine.source_skills[0].write_text("mine")
    elif case == "not a checkout":
        shutil.rmtree(machine.checkout / ".git")
    before = snapshot(machine.home)

    result = developer(machine, "install")

    assert result.returncode == 1
    assert message in result.stderr
    assert snapshot(machine.home) == before


@pytest.mark.parametrize("host, kind", [
    (0, "personal"), (1, "symlink"), (0, "linked folder"), (1, "matching line"),
])
def test_link_does_not_authorize_replacing_a_source_skill(machine, host, kind):
    link = (machine.claude_link, machine.codex_link)[host]
    link.symlink_to(machine.checkout)
    skill = machine.source_skills[host]
    personal = link.parent / "mine/SKILL.md"
    if kind == "linked folder":
        skill.parent.symlink_to(personal.parent)
    else:
        skill.parent.mkdir()
        if kind == "symlink":
            skill.symlink_to(personal)
        elif kind == "matching line":
            skill.write_text(f"Checkout: {machine.checkout}\nmine\n")
        else:
            skill.write_text("mine")
    before = snapshot(machine.home)

    result = developer(machine, "install")

    assert result.returncode == 1 and str(skill.parent) in result.stderr
    assert snapshot(machine.home) == before


@pytest.mark.parametrize("kind", ["file", "link", "dangling", "directory"])
def test_launcher_conflict_precedes_host_writes(machine, kind):
    launcher = machine.launcher
    launcher.parent.mkdir(parents=True)
    if kind == "file":
        stub(launcher, f"# Checkout: {machine.checkout}\necho mine")
    elif kind == "directory":
        launcher.mkdir()
    elif kind == "link":
        launcher.symlink_to(machine.checkout / "skills/tick/pr-pipeline.sh")
    else:
        launcher.symlink_to(machine.home / "missing")
    before = snapshot(machine.home)

    result = developer(machine, "install")

    assert result.returncode == 1 and str(launcher) in result.stderr
    assert snapshot(machine.home) == before


def test_remove_does_not_take_ownership_from_one_matching_line(machine):
    skill, linked = machine.source_skills
    skill.parent.mkdir()
    skill.write_text(f"Checkout: {machine.checkout}\nmine\n")
    linked.parent.symlink_to(skill.parent)
    machine.launcher.parent.mkdir(parents=True)
    stub(machine.launcher, f"# Checkout: {machine.checkout}\necho mine")
    before = snapshot(machine.home)

    developer(machine, "remove")

    assert snapshot(machine.home) == before


def test_source_queries_ignore_target_git_environment(machine, monkeypatch, tmp_path):
    git(machine.target, "init", "-q")
    target_head = commit(machine.target, "target")
    worktree = tmp_path / "source worktree"
    git(machine.checkout, "worktree", "add", "-q", "--detach", str(worktree))
    head = git(worktree, "rev-parse", "HEAD")
    assert head != target_head
    git_dir = str(machine.target / ".git")
    monkeypatch.setenv("GIT_DIR", git_dir)
    monkeypatch.setenv("GIT_INDEX_FILE", str(machine.target / ".git/index"))

    result = developer(machine, "install", worktree)

    assert result.returncode == 0, result.stderr
    assert f"Commit: {head}\n" in result.stdout
    assert launch(machine, "version").stdout == f"Source: {worktree}\nCommit: {head}\n"
    (worktree / "skills/status/status.sh").write_text('echo "$GIT_DIR"\n')
    assert launch(machine, "status").stdout == git_dir + "\n"
    assert launch(machine, "version").stdout.endswith(f"{head} with local changes\n")


def test_target_git_dir_cannot_turn_an_archive_into_a_checkout(machine, monkeypatch):
    shutil.rmtree(machine.checkout / ".git")
    monkeypatch.setenv("GIT_DIR", str(machine.upstream / ".git"))
    before = snapshot(machine.home)

    result = developer(machine, "install")

    assert result.returncode == 1 and "Git checkout" in result.stderr
    assert snapshot(machine.home) == before


def test_install_checks_source_status_before_writing(machine):
    (machine.checkout / ".git/index").write_bytes(b"invalid index")
    before = snapshot(machine.home)

    result = developer(machine, "install")

    assert result.returncode != 0 and snapshot(machine.home) == before


def test_failed_git_status_cannot_report_a_clean_commit(machine):
    assert developer(machine, "install").returncode == 0
    (machine.checkout / ".git/index").write_bytes(b"invalid index")

    result = launch(machine, "version")

    assert result.returncode == 3 and "Commit:" not in result.stdout


@pytest.mark.parametrize("variable, value", [
    ("CLAUDE_CONFIG_DIR", ".claude"), ("CLAUDE_CONFIG_DIR", "multiline"),
    ("PR_PIPELINE_HOME", "."), ("PR_PIPELINE_HOME", ""),
])
def test_invalid_environment_paths_block_install_and_remove(machine, monkeypatch, variable, value):
    if value == "multiline":
        value = str(machine.home / "claude\nsecond line")
    if variable == "PR_PIPELINE_HOME":
        machine.target = machine.checkout
    before, state = snapshot(machine.home), snapshot(machine.target)
    monkeypatch.setenv(variable, value)

    result = developer(machine, "install")

    assert result.returncode != 0 and variable in result.stderr
    assert snapshot(machine.home) == before and snapshot(machine.target) == state
    monkeypatch.delenv(variable)
    assert developer(machine, "install").returncode == 0
    before, state = snapshot(machine.home), snapshot(machine.target)
    monkeypatch.setenv(variable, value)
    result = developer(machine, "remove")
    assert result.returncode != 0 and variable in result.stderr
    assert snapshot(machine.home) == before and snapshot(machine.target) == state


@pytest.mark.parametrize("action", ["install", "remove"])
def test_changed_claude_home_cannot_split_a_selection(machine, monkeypatch, action):
    custom = machine.home / "custom claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom))
    assert developer(machine, "install").returncode == 0
    before = snapshot(machine.home)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")

    result = developer(machine, action)

    assert result.returncode != 0 and "CLAUDE_CONFIG_DIR" in result.stderr
    assert str(custom) in result.stderr
    assert snapshot(machine.home) == before
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom))
    assert developer(machine, "remove").returncode == 0
    assert not (custom / "skills/pr-pipeline").is_symlink()
    assert not (custom / "skills/pr-pipeline-source").exists()


@pytest.mark.parametrize("override", ["checkout", "codex_link"])
def test_revert_requires_clearing_the_development_override(machine, monkeypatch, override):
    assert developer(machine, "install").returncode == 0
    monkeypatch.setenv("PR_PIPELINE_HOME", str(getattr(machine, override)))
    assert developer(machine, "install").returncode == 0
    before = snapshot(machine.home)

    result = developer(machine, "remove")

    assert result.returncode != 0 and "unset PR_PIPELINE_HOME" in result.stderr
    assert snapshot(machine.home) == before
    monkeypatch.delenv("PR_PIPELINE_HOME")
    assert developer(machine, "remove").returncode == 0


@pytest.mark.parametrize("competitor", ["same home", "different claude", "remove", "setup"])
def test_concurrent_writers_cannot_split_a_selection(machine, competitor, monkeypatch):
    # Hold the first installer inside the last host query, after its preflight
    # starts. Only the first process sees the gate.
    if competitor == "remove":
        assert developer(machine, "install").returncode == 0
    gate = machine.commands / "ready"
    resume = machine.commands / "resume"
    stub(machine.commands / "codex", f"""
if [[ -n "${{PAUSE_LISTING:-}}" ]]; then
    touch "{gate}"
    while [[ ! -f "{resume}" ]]; do sleep 0.05; done
fi
echo '{{"installed":[]}}'
""")
    before = snapshot(machine.home)
    script = machine.checkout / "skills/setup/developer-install.sh"
    first = subprocess.Popen(["bash", script, "install"], cwd=machine.target,
                             env={**os.environ, "PAUSE_LISTING": "1"},
                             text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for _ in range(200):
            if gate.exists() or first.poll() is not None:
                break
            time.sleep(0.05)
        assert gate.exists()
        if competitor == "different claude":
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(machine.home / "other claude"))
        if competitor == "remove":
            second = developer(machine, "remove")
        elif competitor == "setup":
            second = setup_launcher_step(machine)
        else:
            second = developer(machine, "install", machine.upstream)
        pending = snapshot(machine.home)
    finally:
        resume.touch()
        _, error = first.communicate(timeout=15)

    assert first.returncode == 0, error
    assert second.returncode != 0 and pending == before
    assert git(machine.upstream, "status", "--porcelain") == ""
    assert git(machine.checkout, "status", "--porcelain") == ""
    assert machine.claude_link.resolve() == machine.codex_link.resolve() == machine.checkout
    assert all(f"Checkout: {machine.checkout}\n" in p.read_text() for p in machine.source_skills)
    assert f"Source: {machine.checkout}\n" in launch(machine, "version").stdout


def test_remove_keeps_an_explicit_codex_plugin_override(machine, monkeypatch):
    assert developer(machine, "install").returncode == 0
    plugin = machine.home / "codex plugin"
    status = plugin / "skills/status/status.sh"
    status.parent.mkdir(parents=True)
    status.write_text("echo codex plugin\n")
    monkeypatch.setenv("PR_PIPELINE_HOME", str(plugin))

    result = developer(machine, "remove")

    assert result.returncode == 0, result.stderr
    assert launch(machine, "status").stdout == "codex plugin\n"


def test_revert_stops_if_the_developer_launcher_was_edited(machine):
    assert developer(machine, "install").returncode == 0
    with machine.launcher.open("a") as script:
        script.write("# personal changes\n")
    before = snapshot(machine.home)

    result = developer(machine, "remove")

    assert result.returncode != 0 and str(machine.launcher) in result.stderr
    assert snapshot(machine.home) == before
    machine.launcher.rename(machine.launcher.with_name("saved"))
    assert developer(machine, "remove").returncode == 0
    assert machine.launcher.read_bytes() == (ROOT / "skills/tick/pr-pipeline.sh").read_bytes()


def test_install_accepts_its_own_result_and_harmless_plugin_records(machine, monkeypatch):
    developer(machine, "install")
    before = snapshot(machine.home)
    # Claude Code lists the linked checkout itself. Codex hides a disabled plugin.
    list_plugins(machine, claude=[{**INSTALLED, "id": "pr-pipeline@skills-dir"},
                                  {**INSTALLED, "id": "pr-pipeline-extras@other"}],
                 codex=[codex_plugin(enabled=False)])
    monkeypatch.setenv("PR_PIPELINE_HOME", str(machine.codex_link))

    result = developer(machine, "install")

    assert result.returncode == 0, result.stderr
    assert snapshot(machine.home) == before


def test_interrupted_install_finishes_on_the_next_run(machine):
    developer(machine, "install")
    complete = snapshot(machine.home)
    # Stop after the first link: its skill is empty and nothing later exists.
    machine.source_skills[0].write_text("")
    machine.codex_link.unlink()
    shutil.rmtree(machine.source_skills[1].parent)
    machine.launcher.unlink()

    result = developer(machine, "install")

    assert result.returncode == 0, result.stderr
    assert snapshot(machine.home) == complete


def test_remove_restores_the_launcher_when_a_skill_folder_has_other_files(machine, monkeypatch):
    developer(machine, "install")
    notes = machine.source_skills[0].with_name("notes.md")
    notes.write_text("mine")
    monkeypatch.setenv("LC_ALL", "C")

    developer(machine, "remove")

    assert notes.read_text() == "mine"
    assert not machine.source_skills[0].exists() and not machine.codex_link.is_symlink()
    assert machine.launcher.read_bytes() == (ROOT / "skills/tick/pr-pipeline.sh").read_bytes()


def test_setup_launcher_step_keeps_the_selection(machine):
    developer(machine, "install")
    before = machine.launcher.read_bytes()

    result = setup_launcher_step(machine)

    assert result.returncode == 0, result.stderr
    assert str(machine.launcher) in result.stdout and "developer-install.sh remove" in result.stdout
    assert machine.launcher.read_bytes() == before


def test_remove_restores_plugin_resolution_and_keeps_operator_files(machine):
    setup_launcher_step(machine)
    before, state = snapshot(machine.home), snapshot(machine.target)
    developer(machine, "install")
    assert snapshot(machine.home) != before

    result = developer(machine, "remove")

    assert result.returncode == 0, result.stderr
    assert snapshot(machine.home) == before
    assert snapshot(machine.target) == state
    assert git(machine.checkout, "status", "--porcelain") == ""
    plugin = machine.home / "plugin cache"
    script = plugin / "skills/status/status.sh"
    script.parent.mkdir(parents=True)
    script.write_text("echo plugin status\n")
    list_plugins(machine, claude=[{**INSTALLED, "installPath": str(plugin)}])
    assert launch(machine, "status").stdout == "plugin status\n"


def test_remove_leaves_another_selection_alone(machine, tmp_path):
    developer(machine, "install")
    before = snapshot(machine.home)
    other = tmp_path / "other checkout"
    subprocess.run(["git", "clone", "-q", str(machine.upstream), str(other)], check=True)

    result = developer(machine, "remove", checkout=other)

    assert result.returncode == 0, result.stderr
    assert "is not selected" in result.stdout
    assert snapshot(machine.home) == before


# --- Helpers ---


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, text=True,
                          capture_output=True).stdout.strip()


def commit(repo, message):
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def stub(path, body):
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)


def codex_plugin(enabled):
    return {"pluginId": "pr-pipeline@pr-pipeline", "name": "pr-pipeline", "enabled": enabled}


def list_plugins(machine, claude=(), codex=()):
    """Answer only the read-only plugin listing, as each real CLI shapes it."""
    for name, value in (("claude", claude if isinstance(claude, dict) else list(claude)),
                        ("codex", {"installed": list(codex), "available": []})):
        listing = machine.commands / f"{name}.json"
        listing.write_text(json.dumps(value))
        stub(machine.commands / name,
             f'[[ "$*" == "plugin list --json" ]] || exit 91\ncat "{listing}"')


def developer(machine, action, checkout=None):
    script = (checkout or machine.checkout) / "skills/setup/developer-install.sh"
    return subprocess.run(["bash", str(script), action], cwd=machine.target,
                          text=True, capture_output=True, timeout=30)


def setup_launcher_step(machine):
    return subprocess.run(["bash", str(machine.checkout / "skills/tick/install-launcher.sh")],
                          cwd=machine.target, text=True, capture_output=True, timeout=30)


def launch(machine, *args):
    return subprocess.run([str(machine.launcher), *args], cwd=machine.target,
                          text=True, capture_output=True, timeout=30)


def snapshot(folder):
    """Every file's bytes and mode, and every link's target, without following links."""
    found = {}
    for parent, folders, files in os.walk(folder):
        for name in folders + files:
            path = Path(parent, name)
            key = str(path.relative_to(folder))
            if path.is_symlink():
                found[key] = os.readlink(path)
            elif path.is_file():
                found[key] = (path.read_bytes(), path.stat().st_mode)
            else:
                found[key] = "folder"
    return found
