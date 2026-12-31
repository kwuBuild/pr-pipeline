"""Reviewer launch through tick, a real Git repository and the real result wrapper."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import tomllib

import pytest

from test_fixer_context import context_repo, issue_ref, write_context  # noqa: F401
from test_launch_discussion import run_launch
from test_smoke_loop import loop_repo  # noqa: F401


NATIVE = pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="Native Linux or macOS workspace")
# Linux also simulates the macOS selection. Only the macOS CI job can prove its sandbox.
HOSTS = ["native", "macos"] if sys.platform == "linux" else ["native"]


@pytest.fixture
def candidate(context_repo):
    repo, env = context_repo
    env["LOOP_TEST_STAGE"] = "review"
    (repo / "label").write_text("ai:implemented")
    write_context(repo, "## Summary\nCloses #7", [issue_ref("example/loop", 7)], {
        "example/loop#7": {"title": "Check the output", "body": "Return one result."},
    })
    base = env["LOOP_TEST_SHA"]
    (repo / "answer").write_text("one\n")
    git(repo, env, "add", "answer")
    git(repo, env, "commit", "-qm", "Return one result")
    env["LOOP_TEST_SHA"] = git(repo, env, "rev-parse", "HEAD")
    binary = Path(env["PATH"].split(os.pathsep)[0])
    # Permit the controller's local transfer. The existing peer still owns every remote fetch.
    offline = binary / "git-offline"
    offline.write_text(offline.read_text().replace(
        'if "fetch" in args:',
        'if "fetch" in args and any(a.startswith("file://") for a in args):\n'
        '    os.execv(git, [git, *args])\nif "fetch" in args:',
    ))
    (binary / "codex").write_text(f"#!{sys.executable}\n" + REVIEWER)
    return repo, env, base


@NATIVE
@pytest.mark.parametrize("host", HOSTS)
def test_review_can_edit_a_separate_copy_and_return_a_pinned_verdict(candidate, host, tmp_path):
    repo, env, base = candidate
    if host == "macos":
        developer = simulate_macos(env, tmp_path)
    run_launch(repo, env)
    control = repo / ".claude/worktrees/pr-7"
    proof = await_result(control)
    project = Path(proof["cwd"])

    assert project != control, "review and controller must have distinct directories"
    assert project.parent == control.with_name("pr-7-scrub")
    assert git(project, env, "rev-parse", "HEAD") == env["LOOP_TEST_SHA"]
    assert git(project, env, "rev-parse", "HEAD^") == base
    assert git(project, env, "remote") == ""
    assert (project / ".git").is_dir()
    assert not (project / ".git/objects/info/alternates").exists()
    assert (project / "answer").read_text() == "experiment\n"
    assert (control / "answer").read_text() == (repo / "answer").read_text() == "one\n"
    assert proof["discussion"] == "Return one result."
    assert Path(proof["result"]).parent == control
    assert json.loads((control / "review.json").read_text())["verdict"] == "ready_for_human"
    marker = json.loads((control / "dispatch.json").read_text())
    assert (marker["base_sha"], marker["head_sha"]) == (base, env["LOOP_TEST_SHA"])

    args = proof["argv"]
    prompt = " ".join(next(a for a in args if "Review PR #7" in a).split())
    assert "writable disposable project" in prompt
    assert "review-compare" in prompt and "$REVIEW_PROJECT" in prompt
    assert "mutation" in prompt and "write your own test" in prompt
    assert "equivalent" in prompt and "unmodified submission" in prompt
    assert "A failure caused only by your edits" in prompt
    assert "-s" not in args and "--ignore-user-config" in args and "--ignore-rules" in args
    settings = tomllib.loads("\n".join(args[i+1] for i, arg in enumerate(args) if arg == "-c"))
    assert settings["approval_policy"] == "never"
    assert args[args.index("--web-search") + 1] == "disabled"
    rules = settings["permissions"][settings["default_permissions"]]
    assert rules["network"]["enabled"] is False
    fs = rules["filesystem"]
    assert fs[":minimal"] == "read"
    assert fs[":workspace_roots"] == {".": "write"}
    assert fs[str(Path(proof["context"]).parent)] == "read"
    assert fs[str(project.parent / ".agents/skills")] == "read"
    python = Path(proof["python"])
    assert python.parent.parent.parent == project.parent
    assert python.readlink() == Path(sys.executable).resolve()
    assert fs[str(python.parent.parent)] == "read"
    assert Path(settings["shell_environment_policy"]["set"]["TMPDIR"]).parent == project
    comparisons, = project.parent.glob("comparisons-*")
    assert fs[str(comparisons)] == "write"
    for path, mode in fs.items():
        if not path.startswith(":"):
            assert mode == ("write" if Path(path) == comparisons else "read")
            for protected in (control / "dispatch.json", control / "review.json",
                              project.parent / ".codex/auth.json", repo / ".git"):
                assert not protected.is_relative_to(path)
    if host == "macos":
        assert fs[str(developer / "bin/git")] == "read"
        assert str(developer) not in fs and str(developer / "bin") not in fs

    run_launch(repo, env)
    assert (repo / "label").read_text() == "ai:ready-for-human"
    assert not project.parent.exists()
    archive = control.parent / ".harvest-evidence" / f"pr-7-{marker['dispatch_id']}"
    assert (archive / "scratch/answer").read_text() == "one\n"
    assert json.loads((archive / "review.json").read_text())["verdict"] == "ready_for_human"
    assert recorded_mode(repo) == "disposable"


@NATIVE
@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("version,auto", [("0.177.4", False), ("0.180.0", True)])
def test_legacy_and_explicit_approval_remain_read_only_at_start(candidate, version, auto, host, tmp_path):
    repo, env, _ = candidate
    if host == "macos":
        simulate_macos(env, tmp_path)
    if auto:
        env["PR_PIPELINE_REVIEW_AUTO_APPROVAL"] = "1"
    codex = Path(env["PATH"].split(os.pathsep)[0]) / "codex"
    codex.write_text(codex.read_text().replace("codex-cli 0.180.0", "codex-cli " + version))
    run_launch(repo, env)

    control = repo / ".claude/worktrees/pr-7"
    proof = await_result(control)
    args = proof["argv"]
    assert args[args.index("-s") + 1] == "read-only" and "-C" not in args
    assert ('approvals_reviewer="auto_review"' in args) is auto
    assert "review-compare" not in next(a for a in args if "Review PR #7" in a)
    assert Path(proof["cwd"]) == control
    assert not list(control.with_name("pr-7-scrub").glob("project-*"))
    assert recorded_mode(repo) == ("automatic-approval" if auto else "read-only")


@NATIVE
@pytest.mark.parametrize("fault", ["copy", "macos-tools"])
def test_project_setup_failure_holds_the_review_without_launch(candidate, fault, tmp_path):
    repo, env, _ = candidate
    if fault == "copy":
        offline = Path(env["PATH"].split(os.pathsep)[0]) / "git-offline"
        offline.write_text(offline.read_text().replace('os.execv(git, [git, *args])', 'sys.exit(1)'))
    else:
        simulate_macos(env, tmp_path)
        (tmp_path / "bin/xcrun").write_text("#!/bin/sh\nexit 1\n")

    run_launch(repo, env)

    assert (repo / "label").read_text() == "ai:needs-human-decision"
    assert "cannot prepare the review project" in (repo / "posted-comment.md").read_text()
    assert not (repo / ".claude/worktrees/pr-7").exists()
    assert not (repo / ".claude/worktrees/pr-7-scrub").exists()


@pytest.mark.parametrize("package", ["codex-linux-x64", "codex-darwin-arm64", "codex-darwin-x64"])
@pytest.mark.parametrize("install", ["node_modules/@openai/codex/bin/codex.js", ".local/bin/codex"])
def test_profile_exposes_the_codex_runtime_without_granting_home(tmp_path, monkeypatch, install, package):
    import review_workspace

    launcher = tmp_path / install
    launcher.parent.mkdir(parents=True)
    platform = tmp_path / "node_modules/@openai" / package
    platform.mkdir(parents=True)
    launcher.write_text("")
    launcher.chmod(0o755)
    binary = tmp_path / "bin"
    binary.mkdir()
    (binary / "codex").symlink_to(launcher)
    monkeypatch.setenv("PATH", str(binary))
    args = review_workspace.permissions(tmp_path / "context", {}, tmp_path / "tools", tmp_path / "comparisons")
    settings = tomllib.loads("\n".join(args[1::2]))
    fs = settings["permissions"]["review"]["filesystem"]
    expected = launcher.parents[1] if launcher.name == "codex.js" else launcher
    assert fs[str(expected)] == "read"
    if launcher.name == "codex.js":
        assert fs[str(platform)] == "read"
    for parent in expected.parents:
        assert str(parent) not in fs


def test_workspace_uses_physical_paths_when_scratch_is_an_alias(candidate, tmp_path):
    """macOS reaches /var through a symlink, but its sandbox matches the target path."""
    import native_skills
    import review_workspace

    repo, env, base = candidate
    physical = tmp_path / "private/scrub"
    physical.mkdir(parents=True)
    (tmp_path / "alias").symlink_to(tmp_path / "private", target_is_directory=True)
    scrub = tmp_path / "alias/scrub"
    commands = {"PATH": env["PATH"], "HOME": str(scrub)}
    skills = native_skills.prepare_reviewer(install_root=Path(__file__).parents[2], scrub_dir=scrub)
    work = review_workspace.prepare(repo, base, env["LOOP_TEST_SHA"], repo, skills, commands)

    assert work.project.parent == physical and work.tmp.parent == work.project
    assert commands["HOME"] == str(physical)
    assert commands["PATH"].startswith(str(physical))
    assert str(tmp_path / "alias") not in " ".join(work.arguments())
    assert f'"{physical / ".agents/skills"}"="read"' in " ".join(work.permissions)


@pytest.mark.skipif(sys.platform != "linux", reason="Simulated macOS tools")
@pytest.mark.parametrize("retained", [None, ".gitconfig", ".config/git/config"])
def test_macos_commands_use_developer_git_and_readable_empty_configuration(candidate, tmp_path, monkeypatch, retained):
    """The /usr/bin/git shim needs caches outside the profile. Git also stops when
    the sandbox denies its user configuration, which is only missing on Linux."""
    import review_workspace

    repo, env, base = candidate
    developer = simulate_macos(env, tmp_path)
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    home = tmp_path / "scrub"
    home.mkdir()
    stale = "[format]\n    pretty = format:STALE\n"
    if retained:
        (home / retained).parent.mkdir(parents=True, exist_ok=True)
        (home / retained).write_text(stale)
    commands = {"PATH": env["PATH"], "HOME": str(home)}
    work = review_workspace.prepare(repo, base, env["LOOP_TEST_SHA"], repo, {}, commands)

    log = subprocess.check_output(["git", "log", "-1"], cwd=work.project, env=commands, text=True, timeout=30)
    assert log.startswith("commit " + env["LOOP_TEST_SHA"]), log
    if retained:
        assert (home / retained).read_text() == stale
    result = subprocess.run(["git", "log", "-1", "--format=%H two words"], cwd=work.project, env=commands,
                            capture_output=True, text=True, timeout=30)
    assert result.stdout == env["LOOP_TEST_SHA"] + " two words\n", result.stderr
    assert (developer / "used").exists()
    fs = tomllib.loads("\n".join(work.permissions[1::2]))["permissions"]["review"]["filesystem"]
    tools, = home.glob("tools-*")
    for path in (developer / "bin/git", developer / "libexec/git-core", developer / "share/git-core", tools):
        assert fs[str(path)] == "read" and path.exists()
    private = tools / "git-home"
    assert (private / ".gitconfig").read_text() == "" and not list((private / ".config/git").iterdir())
    assert str(developer) not in fs
    for path in fs:
        for reused in (home / ".gitconfig", home / ".config/git/config"):
            assert not reused.is_relative_to(path)


@pytest.mark.skipif(sys.platform != "linux", reason="Simulated macOS tools")
@pytest.mark.parametrize("variable,settings", [("HOME", ".gitconfig"), ("XDG_CONFIG_HOME", "git/config")])
def test_macos_git_keeps_configuration_that_a_command_selects(candidate, tmp_path, monkeypatch, variable, settings):
    """A project's tests can supply their own Git home. Replacing it would change their result."""
    import review_workspace

    repo, env, base = candidate
    simulate_macos(env, tmp_path)
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    home = tmp_path / "scrub"
    home.mkdir()
    commands = {"PATH": env["PATH"], "HOME": str(home)}
    work = review_workspace.prepare(repo, base, env["LOOP_TEST_SHA"], repo, {}, commands)
    own = tmp_path / "own"
    (own / settings).parent.mkdir(parents=True)
    (own / settings).write_text("[review]\n    fixture = selected\n")

    result = subprocess.run(["git", "config", "review.fixture"], cwd=work.project,
                            env={**commands, variable: str(own)}, capture_output=True, text=True, timeout=30)
    assert result.stdout == "selected\n", result.stderr


@NATIVE
@pytest.mark.parametrize("host", HOSTS)
def test_preflight_refuses_unrestricted_commands_before_a_model_call(tmp_path, host):
    """A CLI that just runs the supplied check on the host cannot pass."""
    binary = tmp_path / "codex"
    record = tmp_path / "commands"
    binary.write_text(f"""#!{sys.executable}
import json, subprocess, sys
with open({str(record)!r}, "a") as out:
    print(json.dumps(sys.argv[1:]), file=out)
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.180.0")
elif sys.argv[1] == "sandbox":
    raise SystemExit(subprocess.run(sys.argv[sys.argv.index("--") + 1:]).returncode)
else:
    raise SystemExit(9)
""")
    binary.chmod(0o755)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "HOME": str(tmp_path), "PR_PIPELINE_PYTHON": sys.executable}
    if host == "macos":
        (tmp_path / "bin").mkdir()
        simulate_macos(env, tmp_path)
    result = subprocess.run(
        ["bash", str(Path(__file__).parents[1] / "preflight.sh")],
        env=env, cwd=tmp_path, timeout=30, capture_output=True, text=True,
    )
    calls = [json.loads(line) for line in record.read_text().splitlines()]
    assert [call[0] for call in calls] == ["--version", "sandbox"]
    assert 'default_permissions="review"' in calls[1]
    assert "review-compare" in calls[1][calls[1].index("-c", calls[1].index("--")) + 1]
    assert result.returncode != 0 and "FAIL(sandbox)" in result.stdout
    assert "PREFLIGHT OK" not in result.stdout


@pytest.mark.skipif(sys.platform != "linux", reason="Simulated macOS selection")
@pytest.mark.parametrize("version,auto,passes", [
    ("0.180.0", "0", True), ("0.177.4", "0", False), ("0.180.0", "1", False),
])
def test_macos_sandbox_only_checks_the_mode_that_launch_selects(candidate, tmp_path, version, auto, passes):
    repo, env, _ = candidate
    simulate_macos(env, tmp_path)
    record = tmp_path / "commands"
    (tmp_path / "bin/codex").write_text(
        f"#!{sys.executable}\nimport sys\nopen({str(record)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        "case = 'ok'\n" + PREFLIGHT.replace("codex-cli 0.180.0", "codex-cli " + version))
    physical = tmp_path / "private"
    physical.mkdir()
    (tmp_path / "var").symlink_to(physical, target_is_directory=True)
    env.update(PR_PIPELINE_REVIEW_AUTO_APPROVAL=auto, TMPDIR=str(tmp_path / "var"))
    result = subprocess.run(
        ["bash", str(Path(__file__).parents[1] / "preflight.sh"), "--sandbox-only"],
        cwd=repo, env=env, timeout=30, capture_output=True, text=True,
    )
    assert (result.returncode == 0) == passes, result.stdout + result.stderr
    assert ("PASS(sandbox): disposable project" in result.stdout) == passes
    calls = record.read_text()
    assert ("sandbox -c" in calls) == passes and "exec " not in calls
    # The alias can hide a missing grant until the native sandbox checks the target.
    assert str(tmp_path / "var") not in calls
    if not passes:
        assert "macOS with Codex CLI 0.180.0 or later" in result.stdout


@NATIVE
@pytest.mark.parametrize("case", ["ok", "missing-command", "missing-write", "wrong-report"])
def test_disposable_preflight_requires_command_write_and_report(candidate, case):
    repo, env, _ = candidate
    binary = Path(env["PATH"].split(os.pathsep)[0]) / "codex"
    binary.write_text(f"#!{sys.executable}\ncase = {case!r}\n" + PREFLIGHT)
    auth = Path(env["HOME"]) / ".codex/auth.json"
    auth.parent.mkdir(exist_ok=True)
    auth.write_text("{}")
    result = subprocess.run(
        ["bash", str(Path(__file__).parents[1] / "preflight.sh")],
        cwd=repo, env=env, timeout=30, capture_output=True, text=True,
    )
    assert "PASS(sandbox)" in result.stdout, result.stdout
    assert (result.returncode == 0) == (case == "ok"), result.stdout
    assert ("PREFLIGHT OK" in result.stdout) == (case == "ok")


def test_replay_starts_both_pins_clean_even_after_an_experiment_fails(candidate, tmp_path):
    import review_workspace

    repo, env, base = candidate
    head = env["LOOP_TEST_SHA"]
    home = tmp_path / "scrub"
    home.mkdir()
    commands = {"PATH": env["PATH"], "HOME": str(home)}
    work = review_workspace.prepare(repo, base, head, repo, {}, commands)
    commands["TMPDIR"] = str(work.tmp)
    (work.project / "answer").write_text("deliberate fault\n")
    (work.project / "probe.py").write_text(
        "from pathlib import Path\n"
        "print('observed', Path('answer').read_text().strip() if Path('answer').exists() else 'missing')\n"
        "Path('touched').touch()\n"
        "raise SystemExit(0 if Path('answer').exists() else 3)\n"
    )
    result = subprocess.run(
        ["review-compare", "sh", "-c", 'python3 - < "$REVIEW_PROJECT/probe.py"'],
        cwd=work.project, env=commands, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode != 0, "a failed base command must be visible"
    assert result.stdout.splitlines() == [
        f"base {base}", "observed missing", "base exit 3",
        f"head {head}", "observed one", "head exit 0",
    ], result.stderr
    assert (work.project / "answer").read_text() == "deliberate fault\n"
    assert (repo / "answer").read_text() == "one\n"
    assert not (work.project / "touched").exists()
    comparisons, = home.glob("comparisons-*")
    assert not list(comparisons.iterdir())


def test_comparison_sets_the_commands_working_directory(candidate, tmp_path):
    import review_workspace

    repo, env, base = candidate
    head = env["LOOP_TEST_SHA"]
    home = tmp_path / "scrub"
    home.mkdir()
    commands = {"PATH": env["PATH"], "HOME": str(home)}
    work = review_workspace.prepare(repo, base, head, repo, {}, commands)
    commands.update(PWD=str(work.project), TMPDIR=str(work.tmp))
    (work.project / "answer").write_text("edited\n")
    # Use a direct child. Running through a shell can repair a stale PWD
    # before tools such as GNU Make import it.
    check = (
        "import os; from pathlib import Path; "
        "here = Path(os.environ['PWD']); "
        "assert (Path(os.environ['REVIEW_PROJECT']) / 'answer').read_text() == 'edited\\n'; "
        "p = here / 'answer'; print(p.read_text().strip() if p.exists() else 'missing'); "
        "assert here.samefile(Path.cwd())"
    )
    result = subprocess.run(
        ["review-compare", "python", "-c", check],
        cwd=work.project, env=commands, capture_output=True, text=True, timeout=30,
    )
    assert result.stdout.splitlines() == [
        f"base {base}", "missing", "base exit 0",
        f"head {head}", "one", "head exit 0",
    ], result.stderr
    assert result.returncode == 0


def test_comparison_does_not_inherit_the_editable_projects_settings(candidate, tmp_path):
    import review_workspace

    repo, env, _ = candidate
    (repo / "test_value.py").write_text("import warnings\ndef test_value(): warnings.warn('old')\n")
    git(repo, env, "add", "test_value.py")
    git(repo, env, "commit", "-qm", "Report a warning")
    base = git(repo, env, "rev-parse", "HEAD")
    (repo / "pytest.ini").write_text("[pytest]\nfilterwarnings = error\n")
    git(repo, env, "add", "pytest.ini")
    git(repo, env, "commit", "-qm", "Reject warnings")
    head = git(repo, env, "rev-parse", "HEAD")
    home = tmp_path / "scrub"
    home.mkdir()
    commands = {"PATH": env["PATH"], "HOME": str(home), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    work = review_workspace.prepare(repo, base, head, repo, {}, commands)
    commands["TMPDIR"] = str(work.tmp)

    for policy in ("error", "ignore"):
        (work.project / "pytest.ini").write_text(f"[pytest]\nfilterwarnings = {policy}\n")
        result = subprocess.run(
            ["review-compare", "python", "-m", "pytest", "-q", "test_value.py"],
            cwd=work.project, env=commands, capture_output=True, text=True, timeout=30,
        )
        assert "base exit 0" in result.stdout.splitlines(), (result.stdout, result.stderr)
        assert "head exit 1" in result.stdout.splitlines() and result.returncode == 1


@NATIVE
def test_harvest_disposes_of_read_only_experiments(candidate):
    repo, env, _ = candidate
    run_launch(repo, env)
    control = repo / ".claude/worktrees/pr-7"
    project = Path(await_result(control)["cwd"])
    protected = repo / "kept"
    protected.mkdir()
    (protected / "result").write_text("keep")
    cache = project / "cache"
    cache.mkdir()
    (cache / "result").write_text("experiment")
    (cache / "external").symlink_to(protected, target_is_directory=True)
    cache.chmod(0o555)
    protected.chmod(0o555)
    try:
        run_launch(repo, env)
        assert (repo / "label").read_text() == "ai:ready-for-human"
        assert not project.parent.exists()
        assert (protected / "result").read_text() == "keep"
        assert protected.stat().st_mode & 0o777 == 0o555
    finally:
        protected.chmod(0o755)
        if cache.exists():
            cache.chmod(0o755)


def test_failed_disposal_reports_the_retained_path(monkeypatch, tmp_path, capsys):
    import tick

    scrub = tmp_path / "pr-7-scrub"
    scrub.mkdir()

    def unavailable(*args, **kwargs):
        raise OSError("filesystem unavailable")

    monkeypatch.setattr(tick.shutil, "rmtree", unavailable)
    tick.cleanup_scratch(str(tmp_path / "pr-7"))
    diagnostic = capsys.readouterr().err
    assert str(scrub) in diagnostic and "filesystem unavailable" in diagnostic


def test_disposable_checkout_preserves_shallow_history_boundaries(candidate, tmp_path):
    import review_compare

    repo, env, _ = candidate
    git(repo, env, "commit", "--allow-empty", "-qm", "Second change")
    shallow = tmp_path / "shallow"
    git(repo, env, "clone", "-q", "--depth=2", repo.as_uri(), str(shallow))
    base, head = (git(shallow, env, "rev-parse", rev) for rev in ("HEAD^", "HEAD"))
    copy = review_compare.copy_project(shallow, tmp_path, base, head)

    assert git(copy, env, "rev-list", "HEAD").splitlines() == [head, base]
    assert git(copy, env, "remote") == ""


# --- Helpers ---


def simulate_macos(env, root):
    """Select macOS in child processes. This says nothing about Seatbelt enforcement.

    Changing sys.platform would also change process identity, which the
    launched wrapper reads outside this environment.
    """
    site = root / "macos-site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(
        "import os\nhost = os.uname()\nos.uname = lambda: os.uname_result(('Darwin', *host[1:]))\n")
    developer = root / "Xcode beta.app/Contents/Developer/usr"
    for name in ("bin", "libexec/git-core", "share/git-core"):
        (developer / name).mkdir(parents=True)
    git = env.get("LOOP_TEST_GIT") or shutil.which("git")
    for path, body in (
        (developer / "bin/git", f'touch "{developer}/used"\nexec "{git}" "$@"\n'),
        (root / "bin/uname", "echo Darwin\n"),
        (root / "bin/xcrun", f'[ "$*" = "--find git" ] && echo "{developer}/bin/git"\n'),
    ):
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
    env["PATH"] = f"{root / 'bin'}:{env['PATH']}"
    env["PYTHONPATH"] = str(site)
    return developer


def recorded_mode(repo):
    from test_smoke_loop import tick_entries

    [entry] = [entry for entry in tick_entries(repo) if entry["action"] == "model_resolved"]
    return entry["details"]["workspace"]


def git(repo, env, *args):
    return subprocess.check_output([env["LOOP_TEST_GIT"], *args], cwd=repo, env=env, text=True).strip()


def await_result(control):
    for _ in range(300):
        if (control / "completion.json").is_file():
            break
        time.sleep(0.05)
    assert (control / "completion.json").is_file(), (control / "stderr.log").read_text()
    return json.loads((control / "proof.json").read_text())


REVIEWER = r'''
import json, os, re, shutil, sys
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.180.0")
    sys.exit(0)
assert args[0] == "exec"
out = Path(args[args.index("-o") + 1])
if "-C" in args:
    os.chdir(args[args.index("-C") + 1])
prompt = next(a for a in args if "Review PR #7" in a)
context = Path(re.search(r"Read the complete launch context in `([^`]+)`", prompt).group(1))
discussion = json.loads(context.read_text())
if Path.cwd() != out.parent:
    Path("answer").write_text("experiment\n")
(out.parent / "proof.json").write_text(json.dumps({
    "python": shutil.which("python"), "cwd": str(Path.cwd()), "argv": args, "result": str(out), "context": str(context),
    "discussion": "".join(discussion["issues"][0]["bodyParts"]),
}))
out.write_text(json.dumps({
    "report_protocol_version": 2, "verdict": "ready_for_human", "findings": [],
    "reasoning": "No changes requested.", "scope": "Offline fixture.",
    "verification": "Fixture verdict on the submitted commit.", "risks": "No real provider.",
    "observations": "",
}))
'''


PREFLIGHT = r'''
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.180.0")
    sys.exit(0)
assert 'default_permissions="review"' in args
if args[0] == "sandbox":
    context = Path(args[-3]).read_text().strip()
    candidate = Path("candidate").read_text().strip()
    Path("experiment").write_text(candidate)
    Path(os.environ["TMPDIR"], "output").write_text(context)
    print(context)
    print(candidate)
    sys.exit(0)
assert args[0] == "exec" and "-C" in args and "-s" not in args
project = Path(args[args.index("-C") + 1])
context = Path("evidence/discussion.json").read_text().strip()
candidate = (project / "candidate").read_text().strip()
if case != "missing-write":
    (project / "checked").write_text(candidate)
values = [context, candidate]
if case != "missing-command":
    print(json.dumps({"type": "item.completed", "item": {
        "type": "command_execution", "status": "completed", "exit_code": 0,
        "aggregated_output": "\n".join(values),
    }}))
Path(args[args.index("-o") + 1]).write_text(json.dumps({
    "report_protocol_version": 2, "verdict": "ready_for_human", "findings": [],
    "reasoning": "No changes requested.", "scope": "Offline fixture.",
    "verification": "missing" if case == "wrong-report" else " ".join(values),
    "risks": "No real provider.", "observations": "",
}))
'''
