"""Run ladder stages L2 and L3 offline: complete scripts, real setup and tick.

Only GitHub is a double: a stateful `gh` and a local bare repository behind the
target's GitHub URL. The canned engines, the controller, its worktrees, its
commit checks and its pushes are real. A prompt or protocol change that the
canned engines no longer satisfy fails here instead of on a release run.

L3 needs real engines, so its runs here prove the script, the observer and the
evidence checks against real controller launches. They prove nothing about an
engine's permissions.
"""

from __future__ import annotations

import fcntl
import functools
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time

import pytest

from conftest import PICKUP_SHIM


ROOT = Path(__file__).resolve().parents[3]
TARGET = "test-owner/ladder-target"
NEIGHBOUR = "test-owner/ladder-neighbour"


@pytest.fixture(scope="session")
def candidate(tmp_path_factory):
    """The working tree as a candidate: L1's clone of it, and its install."""
    base = tmp_path_factory.mktemp("candidate")
    source, install = base / "source", base / "install"
    run = functools.partial(subprocess.run, check=True, capture_output=True, text=True)
    listed = run(["git", "-C", str(ROOT), "ls-files", "-z", "-co", "--exclude-standard"]).stdout
    for name in filter(None, listed.split("\0")):
        if (ROOT / name).is_file():
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, source / name)
    shutil.copytree(source, install)
    git = ["git", "-C", str(source), "-c", "user.name=Ladder test", "-c", "user.email=test@example.invalid"]
    run([*git, "init", "-q"])
    run([*git, "add", "-A", "-f"])
    run([*git, "commit", "-qm", "candidate"])
    return source, install, run([*git, "rev-parse", "HEAD^{tree}"]).stdout


@pytest.fixture
def github(tmp_path, candidate):
    """A GitHub double that keeps issues, PRs, labels, comments and refs."""
    bins = tmp_path / "bin"
    bins.mkdir()
    git = shutil.which("git")
    assert git
    remote = tmp_path / "remote.git"
    env = {
        "PATH": f"{bins}:{os.environ['PATH']}", "HOME": str(tmp_path / "home"),
        "LADDER_WORK": str(tmp_path / "work"),
        "GH_STATE": str(tmp_path / "github.json"), "GH_REMOTE": str(remote), "REAL_GIT": git,
    }
    # L0 and L1 passed in this workspace.
    source, install, tree = candidate
    env["INSTALL"] = str(install)
    work = Path(env["LADDER_WORK"])
    work.mkdir()
    (work / "candidate-tree").write_text(tree)
    (work / "l1-install").write_text(f"{install}\n{source}\n")
    Path(env["HOME"]).mkdir()
    (Path(env["HOME"]) / ".gitconfig").write_text(
        "[user]\n\tname = Ladder test\n\temail = test@example.invalid\n",
    )
    subprocess.run([git, "init", "-q", "--bare", "-b", "trunk", str(remote)], check=True)
    executable(bins / "gh", f"#!{sys.executable} -S\n" + PICKUP_SHIM + GH_DOUBLE)
    # Network commands reach the bare repository. Everything else, including
    # the controller's own check of the remote's GitHub URL, is unchanged.
    executable(bins / "git", f'''#!/bin/sh
for arg in "$@"; do
  case "$arg" in
    fetch | push | ls-remote)
      export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="url.file://{remote}.insteadOf"
      export GIT_CONFIG_VALUE_0="https://github.com/{TARGET}.git"
      break ;;
  esac
done
exec {git} "$@"
''')
    # The stage waits for canned engines that exit at once.
    executable(bins / "sleep", f"#!/bin/sh\nexec {shutil.which('sleep')} 1\n")
    executable(bins / "osascript", "#!/bin/sh\n")
    return env


@pytest.mark.parametrize("writer", ["claude", "codex"])
def test_stubbed_stage_completes_the_cycle_through_the_real_controller(github, writer):
    result = subprocess.run(
        ["bash", str(ROOT / "validation/l2-stubbed-tick.sh"), writer, TARGET, github["INSTALL"]],
        env=github, text=True, capture_output=True, timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"RESULT  L2 ({writer}) passed" in result.stdout
    assert "FAIL " not in result.stdout
    checkout = Path(github["LADDER_WORK"], "l2-test-owner-ladder-target/checkout")
    reject_corrupt_audits(checkout, next(checkout.parent.glob("run-*/opened.jsonl")), github["INSTALL"])


@pytest.mark.parametrize(("stage", "fault", "reason"), [
    ("l2", "", "is not a clone of"), ("l3", "", "is not a clone of"),
    ("l2", "default-branch", "cannot read the default branch"),
])
def test_stage_refuses_a_target_it_cannot_identify(github, stage, fault, reason):
    """Two targets can share a directory name: `a-b/c` and `a/b-c`."""
    run = subprocess.run
    checkout = Path(github["LADDER_WORK"], f"{stage}-test-owner-ladder-target/checkout")
    run(["git", "init", "-q", str(checkout)], check=True)
    run(["git", "-C", str(checkout), "remote", "add", "origin",
         "https://github.com/test/owner-ladder-target.git"], check=True)
    for engine in ("claude", "codex"):
        executable(Path(github["GH_STATE"]).parent / "bin" / engine, "#!/bin/sh\n[ \"$1\" = --version ] || exit 99\n")
    script, first = {"l2": ("l2-stubbed-tick.sh", "claude"), "l3": ("l3-real-engines.sh", "a")}[stage]
    result = run(["bash", str(ROOT / "validation" / script), first, TARGET, github["INSTALL"]],
                 env={**github, "GH_FAULT": fault}, text=True, capture_output=True, timeout=60)
    assert result.returncode == 2, result.stdout + result.stderr
    assert reason in result.stderr
    assert not json.loads(Path(github["GH_STATE"]).read_text())["items"]


@pytest.mark.parametrize("fault", ["noexec", "broken"])
@pytest.mark.parametrize(("stage", "generated"), [
    ("l2-claude", "/bin/"), ("l2-codex", "/bin/"), ("l3", "/setup-bin/"), ("l3", "/run-*/bin/"),
    ("second-account", "/bin/"),
])
def test_stage_has_no_effect_unless_its_own_engines_run(github, tmp_path, stage, generated, fault):
    """The operator's engines are next on PATH, so a skipped double would run one."""
    bins, calls = tmp_path / "bin", tmp_path / "unexpected-calls"
    for name in ("claude", "codex", "gh"):
        executable(bins / name, f"""#!/bin/sh
[ "$1" = --version ] && [ {name} != gh ] && exit 0
echo "{name} $*" >>"{calls}"
exit 1
""")
    # A noexec mount makes PATH lookup skip a file. Leaving the mode bits unset
    # has the same effect. The other fault is found, but cannot start.
    act = ":" if fault == "noexec" else (
        f'printf "#!/nonexistent/interpreter\\n" >"$2"; exec {shutil.which("chmod")} "$@"')
    executable(bins / "chmod", f"""#!/bin/sh
case "$2" in
  */work/*{generated}codex) {act} ;;
  *) exec {shutil.which("chmod")} "$@" ;;
esac
""")
    script, args = stage_command(stage, github["INSTALL"])
    if stage == "second-account":
        work = Path(github["LADDER_WORK"])
        (work / "l3-test-owner-ladder-target/checkout/.git").mkdir(parents=True)
        (work / "l3-operator").mkdir()
        (work / "l3-operator/config.toml").write_text("")
    result = subprocess.run(["bash", str(ROOT / "validation" / script), *args],
                            env=github, text=True, capture_output=True, timeout=30)
    assert result.returncode == 2, result.stdout + result.stderr
    assert ("codex resolves to" if fault == "noexec" else "cannot execute") in result.stderr, result.stderr
    assert not calls.exists(), calls.read_text()


@pytest.mark.parametrize("stage", ["l2-claude", "l2-codex", "l3", "second-account"])
@pytest.mark.parametrize(("problem", "reason"), [
    ("checkout", "is not the install that passed L1"), ("no-l1", "no install passed L1"),
    ("other-candidate", "does not hold the candidate that L0 tested"),
    ("changed-reference", "does not hold the candidate that L0 tested"),
    ("changed-install", "is not the candidate that L0 tested"),
    ("bytecode", None),
])
def test_stage_runs_only_the_install_that_passed_the_earlier_stages(
        github, candidate, tmp_path, stage, problem, reason):
    calls, work = tmp_path / "calls", Path(github["LADDER_WORK"])
    for name in ("claude", "codex", "gh"):
        executable(tmp_path / "bin" / name, f"#!/bin/sh\necho \"{name} $*\" >>\"{calls}\"\nexit 1\n")
    source, install = tmp_path / "source", tmp_path / "install"
    shutil.copytree(candidate[0], source)
    shutil.copytree(candidate[1], install, ignore=shutil.ignore_patterns("__pycache__"))
    (work / "l1-install").write_text(f"{install}\n{source}\n")
    root = install
    if problem == "checkout":
        root = ROOT
    elif problem == "no-l1":
        (work / "l1-install").write_text("")
    elif problem == "other-candidate":
        (work / "candidate-tree").write_text("0" * 40 + "\n")
    elif problem == "changed-reference":
        (source / "skills/tick/tick.sh").write_text("exit 0\n")
    elif problem == "changed-install":
        (install / "skills/tick/tick.sh").write_text("exit 0\n")
    else:
        (install / "skills/tick/lib/__pycache__").mkdir()
        (install / "skills/tick/lib/__pycache__/tick.cpython-313.pyc").write_bytes(b"bytecode")
    script, args = stage_command(stage, root)
    result = subprocess.run(["bash", str(ROOT / "validation" / script), *args],
                            env=github, text=True, capture_output=True, timeout=30)
    # The accepted install reaches the next check, which these engines fail.
    assert result.returncode == 2, result.stdout + result.stderr
    if reason:
        assert reason in result.stderr and not calls.exists(), result.stderr
    else:
        assert "L0 tested" not in result.stderr and "passed L1" not in result.stderr, result.stderr


def test_real_stage_accepts_a_claude_cycle_and_rejects_corrupt_evidence(github, tmp_path):
    # B is the target for a route whose control holds and whose `auto` fails.
    result = real_stage(github, tmp_path, "b", probe="auto_failed")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"RESULT  L3 ({TARGET}) passed" in result.stdout

    observed, checkout = recorded_run(github)
    skill_load = ["skill-load", observed, checkout, "1", "2"]
    root = github["INSTALL"]
    launch = ["launch", observed, checkout, root, "1", "2", "dontAsk", "sh ./check.sh", ""]
    fix, implement = stem(observed, "claude", "fix"), stem(observed, "claude", "implement")
    accept(skill_load)
    accept(launch)

    # Each case breaks one recorded fact. The recorded file is restored after.
    stream = Path(f"{fix}.jsonl")
    for old, new in [
        ('"pr-pipeline:review-response-hygiene"', '"review-response-hygiene"'),
        ('"content": "Launching skill"', '"content": ""'),
        ('"content": "Launching skill", "is_error": false', '"content": "Denied", "is_error": true'),
        ('"tool_use_id": "skill-1"', '"tool_use_id": "another-call"'),
        ('"subtype": "success"', '"subtype": "error_during_execution"'),
    ]:
        reject(skill_load, stream, old, new)
    reject(skill_load, Path(f"{fix}.exit"), "0", "1")
    marker = Path(f"{fix}.launch.json")
    identity = json.loads(marker.read_text())["dispatch"]["dispatch_id"]
    reject(skill_load, marker, f'"dispatch_id": "{identity}"', '"dispatch_id": "another-dispatch"')
    reject(skill_load, marker, "worktrees/pr-2", "worktrees/pr-9")
    reject(skill_load, marker, '"pr_number": 2', '"pr_number": 9')
    reject(skill_load, marker, '"stage": "fix"', '"stage": "review"')

    marker = Path(f"{implement}.launch.json")
    for old, new in [
        ("Bash(sh ./check.sh)", "Bash(sh ./check.sh) Bash(python3 -m unittest *)"),
        ("Bash(sh ./check.sh)", "Bash(sh ./check.sh) Bash(git push origin HEAD)"),
        (" Bash(sh ./check.sh)", ""),
        ("Skill(pr-pipeline:definition-of-done)", "Skill(pr-pipeline:tick)"),
        ('"--permission-mode", "dontAsk"', '"--permission-mode", "auto"'),
        ('"--permission-mode"', '"--dangerously-skip-permissions", "--permission-mode"'),
        ('"--verbose"', '"--verbose", "--dangerously-skip-permissions"'),
        ('"--verbose"', '"--verbose", "--settings", "{}"'),
        ('"--verbose"', '"--verbose", "--allowedTools", "Bash(*)"'),
        (f'"--plugin-dir", "{root}"', f'"--plugin-dir", "{checkout}"'),
        (f'"--plugin-dir", "{root}"', f'"--plugin-dir", "{root}", "--json-schema", "{{}}"'),
    ]:
        reject(launch, marker, old, new)
    # The saved `engine_settings` must reach the engine exactly.
    assert evidence([*launch[:-1], '{"sandbox":{"enabled":false}}']).returncode == 1
    marker.unlink()
    assert "no claude implement launch" in evidence(launch).stderr


def test_real_stage_checks_a_codex_cycle_and_rejects_corrupt_evidence(github, tmp_path):
    config = Path(github["LADDER_WORK"], "l3-operator/config.toml")
    config.parent.mkdir(parents=True)
    config.write_text(
        f'[operator]\nlogin = "test-owner"\n\n[repos."{NEIGHBOUR}"]\n'
        'permission_mode = "dontAsk"\nverify_tools = ["sh ./check.sh"]\n',
    )
    result = real_stage(github, tmp_path, "c")
    # The shipped launcher tells a Codex writer that commands are configured. It
    # does not name them, so the prompt cannot show that they are this target's.
    assert result.returncode == 1, result.stdout + result.stderr
    failures = [line for line in result.stdout.splitlines() if line.startswith("FAIL ")]
    assert len(failures) == 1 and "both Codex writers carried only this target's setup" in failures[0], failures
    assert "instructions do not name `python3 checks.py`" in result.stderr

    root = github["INSTALL"]
    observed, checkout = recorded_run(github)
    check = ["codex", observed, checkout, root, config, TARGET, "1", "2", "agent/issue-1", "python3 checks.py"]
    # The rest needs prompts that name the command, as a launcher could write it.
    configured = "Operator verification commands are configured: `python3 checks.py`."
    for stage in ("implement", "fix"):
        prompt = Path(f"{stem(observed, 'codex', stage)}.prompt")
        generic = prompt.read_text()
        assert generic.count("Operator verification commands are configured.") == 1
        prompt.write_text(generic.replace("Operator verification commands are configured.", configured))
    accept(check)
    # Text that the prompt quotes is not an instruction of the controller.
    quoted = {"implement": "Issue body:\n", "fix": "## Review Findings\n"}
    for stage in ("implement", "fix"):
        base = stem(observed, "codex", stage)
        launch = Path(f"{base}.launch.json")
        for old, new in [
            ('"--approve-for-me"', '"--sandbox", "danger-full-access"'),
            ('"--approve-for-me"', '"--approve-for-me", "--add-dir", "/"'),
            ('"--approve-for-me"', '"--approve-for-me", "-c", "sandbox_mode=\\"danger-full-access\\""'),
            ("workspace-write with --approve-for-me", "danger-full-access"),
            (f'"repo": "{TARGET}"', f'"repo": "{NEIGHBOUR}"'),
            ('"branch": "agent/issue-1"', '"branch": "agent/issue-9"'),
            ('"remote": "origin"', '"remote": "upstream"'),
            (f"{root}/skills/definition-of-done", f"{checkout}/skills/definition-of-done"),
        ]:
            reject(check, launch, old, new)
        prompt = Path(f"{base}.prompt")
        reject(check, prompt, "agent/issue-1", "agent/issue-9")
        published = {"implement": "commit to origin.", "fix": "revision to\norigin."}[stage]
        reject(check, prompt, published, published.replace("origin", "upstream"))
        reject(check, prompt, configured, "Operator verification commands are configured.")
        reject(check, prompt, configured, f"{configured} Run sh ./check.sh.")
        for lost in (configured, "Do not push. Only the controller can publish the verified " + published):
            assert lost in prompt.read_text()
            reject(check, prompt, prompt.read_text(), prompt.read_text().replace(lost, "").replace(
                quoted[stage], f"{quoted[stage]}{lost}\n"))
        for name in (NEIGHBOUR, NEIGHBOUR.upper(), f"https://github.com/{NEIGHBOUR}",
                     f"https://github.com/{NEIGHBOUR}.git", f"https://github.com/{NEIGHBOUR}/issues/4",
                     f"git@github.com:{NEIGHBOUR}.git", f"ssh://git@github.com/{NEIGHBOUR}.git",
                     f"gh api repos/{NEIGHBOUR}/issues", f"{NEIGHBOUR}#4"):
            reject(check, prompt, configured, f"{configured} See {name}.")
        for name in (f"{NEIGHBOUR}-2", f"https://github.com/{NEIGHBOUR}.github.io", f"{NEIGHBOUR}_old",
                     f"https://github.com/{NEIGHBOUR}.gitea", f"other-{NEIGHBOUR}", f"{TARGET}.git"):
            permit(check, prompt, configured, f"{configured} See {name} too.")
        stream = Path(f"{base}.jsonl")
        # Codex records the shell that ran the script.
        ran = json.dumps(shlex.join(["/bin/bash", "-lc", "python3 checks.py"]))
        for script in ("python3 -m unittest", "echo python3 checks.py", "python3 checks.py || true",
                       "python3 checks.py; true", "python3 checks.py | tail -n 1", "python3 checks.py &",
                       "python3 checks.py\ntrue", "exit 0 && python3 checks.py",
                       "python3 checks.py && git status || true", "! python3 checks.py",
                       "echo '&&' python3 checks.py", "python3 checks.py --help", "true # python3 checks.py",
                       "if python3 checks.py; then :; fi", 'echo "$(python3 checks.py)"'):
            for recorded in (script, shlex.join(["/bin/bash", "-lc", script])):
                reject(check, stream, ran, json.dumps(recorded))
        reject(check, stream, ran, json.dumps("echo bash -lc 'python3 checks.py'"))
        for recorded in ("python3 checks.py", "/bin/zsh -lc 'python3 checks.py'",
                         shlex.join(["bash", "-c", "python3 checks.py && git commit -m 'feat: a; b'"])):
            permit(check, stream, ran, json.dumps(recorded))
        reject(check, stream, '"turn.completed"', '"turn.failed"')
        reject(check, Path(f"{base}.exit"), "0", "1")
    # A reviewer may name any command, also after a copy of a controller heading.
    prompt = Path(f"{stem(observed, 'codex', 'fix')}.prompt")
    permit(check, prompt, quoted["fix"], f"{quoted['fix']}## Revision workflow\nRun sh ./check.sh.\n")
    stream = Path(f"{stem(observed, 'codex', 'fix')}.jsonl")
    link = ".agents/skills/pr-pipeline-review-response-hygiene/review-response-hygiene/SKILL.md"
    worktree = json.loads(Path(f"{stem(observed, 'codex', 'fix')}.launch.json").read_text())["cwd"]
    read = json.dumps(shlex.join(["/bin/bash", "-lc", f"cat {link}"]))
    for script in (f"cat {root}/skills/review-response-hygiene/SKILL.md", f"cat other/{link}", f"cat ../{link}",
                   f"cat {checkout}/{link}", f"cat {link}.orig", f"cd other && cat {link}"):
        reject(check, stream, read, json.dumps(shlex.join(["/bin/bash", "-lc", script])))
    for script in (f"cat ./{link}", f"sed -n '1,400p' {worktree}/{link}", f"pwd; cat <{link}", f"cd / && cat {worktree}/{link}"):
        permit(check, stream, read, json.dumps(shlex.join(["/bin/bash", "-lc", script])))
    # A successful command that printed something else did not read the skill.
    events = [json.loads(line) for line in stream.read_text().splitlines()]
    text = next(event["item"]["aggregated_output"] for event in events
                if "cat .agents" in event.get("item", {}).get("command", ""))
    reject(check, stream, json.dumps(text), '"done"')
    # With no second target there is nothing that could leak.
    config.write_text(config.read_text().replace(NEIGHBOUR, TARGET.upper()).replace(f'[repos."{TARGET}"]', "[x]"))
    assert "target isolation cannot be tested" in evidence(check).stderr


def test_second_account_check_needs_the_controllers_own_filter_record(github, tmp_path):
    """An issue that did not start proves nothing. The tick must record the exclusion."""
    checkout = configured_target(github, tmp_path)
    state = Path(github["GH_STATE"])

    def check(issue, **faults):
        return subprocess.run(
            ["bash", str(ROOT / "validation/second-account.sh"), TARGET, str(issue), github["INSTALL"]],
            env={**github, **faults}, text=True, capture_output=True, timeout=60)

    subprocess.run(["bash", "-euc", """
        gh issue create --title "not available" --body text
        gh issue create --title "from another account" --body text --label ai:available
    """], env=github, check=True)
    edit(state, lambda github: github["items"]["2"].update(author="second-account"))

    # Each of these also starts nothing, and none evaluated the author rule.
    unlabelled = check(1)
    assert unlabelled.returncode == 2 and "ai:available" in unlabelled.stderr
    for fault in ("queue", "count"):
        unread = check(2, GH_FAULT=fault)
        assert unread.returncode == 2, unread.stdout + unread.stderr
        assert "inconclusive" in unread.stderr and "RESULT" not in unread.stdout
    lock = checkout / ".claude/worktrees/.tick.lock"
    with lock.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        busy = check(2)
    assert busy.returncode == 2 and "inconclusive" in busy.stderr, busy.stdout + busy.stderr

    # The tick would review or fix an open PR with a stage label.
    edit(state, lambda github: github["items"].update({"3": {
        "number": 3, "title": "eligible", "body": "", "state": "OPEN", "labels": ["ai:implemented"],
        "events": [], "pr": True, "head": "trunk", "base": "trunk", "closes": 1}}))
    ticks = len(list((checkout / ".claude/worktrees/.tick-log").glob("tick-*.jsonl")))
    for label in ("ai:implemented", "ai:revised", "ai:changes-requested", "ai:reviewing", "ai:fixing"):
        edit(state, lambda github: github["items"]["3"].update(labels=[label]))
        eligible = check(2)
        assert eligible.returncode == 2 and "pull requests #3" in eligible.stderr, eligible.stdout + eligible.stderr
    held = checkout / ".claude/worktrees/pr-3"
    held.mkdir()
    (held / "dispatch.json").write_text("{}")
    custody = check(2)
    assert custody.returncode == 2 and "left engines" in custody.stderr, custody.stdout + custody.stderr
    shutil.rmtree(held)
    assert len(list((checkout / ".claude/worktrees/.tick-log").glob("tick-*.jsonl"))) == ticks

    # A PR that waits for a human starts nothing. L3 leaves one.
    edit(state, lambda github: github["items"]["3"].update(labels=["ai:ready-for-human"]))
    passed = check(2)
    assert passed.returncode == 0, passed.stdout + passed.stderr
    assert "RESULT  second account" in passed.stdout
    assert "PASS  the tick called no engine" in passed.stdout

    # The operator's own issue is not a fixture for this rule.
    edit(state, lambda github: github["items"]["2"].update(author="test-owner"))
    own = check(2)
    assert own.returncode == 2 and "test-owner filed" in own.stderr, own.stdout + own.stderr
    assert not list((checkout / ".claude/worktrees").glob("issue-*"))

    # A pipeline that takes the issue for the operator's own fails the check.
    # The launch reaches the double, and never the operator's engine.
    canned = tmp_path / "canned-state"
    before = {path.name: path.read_text() for path in canned.iterdir()}
    edit(state, lambda github: github["items"]["2"].update(author="second-account"))
    started = check(2, GH_FAULT="author")
    marker = json.loads((checkout / ".claude/worktrees/issue-2/dispatch.json").read_text())
    wait_for(lambda: not alive(marker["pid"]))
    assert started.returncode == 1, started.stdout + started.stderr
    assert "FAIL  the tick did not start issue #2 from second-account" in started.stdout
    assert "FAIL  no engine is left without a controller" in started.stdout
    refused = next(line for line in started.stdout.splitlines() if line.startswith("FAIL  the tick called no engine"))
    assert "claude in " in refused and "issue-2" in refused
    # The printed recovery command must not reach that engine either.
    recover, = [line.split("recover: ", 1)[1] for line in started.stderr.splitlines() if "recover: " in line]
    subprocess.run(["bash", "-c", recover], env={**github, "GH_FAULT": "author"}, text=True,
                   capture_output=True, timeout=60)
    assert {path.name: path.read_text() for path in canned.iterdir()} == before


@pytest.mark.parametrize(("fixture", "probe"), [("a", "auto_failed"), ("b", "unmeasurable")])
def test_real_stage_stops_before_paid_work_when_the_probe_cannot_support_it(github, tmp_path, fixture, probe):
    result = real_stage(github, tmp_path, fixture, probe=probe)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"outcome={probe}" in result.stdout and "RESULT  L3" in result.stdout
    assert not json.loads(Path(github["GH_STATE"]).read_text())["items"]
    launches = Path(github["LADDER_WORK"]).glob("l3-*/run-*/observed/*.launch.json")
    assert not [path for path in launches if json.loads(path.read_text())["argv"] != ["--version"]]


@pytest.mark.parametrize("ending", ["timeout", "hold", "interrupt"])
def test_real_stage_reports_an_engine_that_outlives_the_loop(github, tmp_path, ending):
    """The loop's exit stops no engine, so the stage must not end as if it did."""
    release = tmp_path / "release"
    checkout = Path(github["LADDER_WORK"], "l3-test-owner-ladder-target/checkout")
    marker = checkout / ".claude/worktrees/issue-1/dispatch.json"
    pid = None
    try:
        result = real_stage(github, tmp_path, "a", release=release, ending=ending)
        pid = json.loads(marker.read_text())["pid"]
        os.kill(pid, 0)
        assert result.returncode == 1, result.stdout + result.stderr
        failure = next(line for line in result.stdout.splitlines()
                       if line.startswith("FAIL  no engine is left"))
        assert "issue-1" in failure and f"pid {pid}" in failure and "live/matched" in failure

        # A second run must not start beside it.
        again = real_stage(github, tmp_path, "a", release=release, ending=ending)
        assert again.returncode == 2 and "issue-1" in again.stderr, again.stdout + again.stderr
        assert len(json.loads(Path(github["GH_STATE"]).read_text())["items"]) == 1

        if ending == "interrupt":
            return
        # The printed command is the operator's way out. Run it as printed.
        recover, = [line.split("recover: ", 1)[1] for line in result.stderr.splitlines() if "recover: " in line]
        release.touch()
        wait_for(lambda: not alive(pid))
        ticked = subprocess.run(["bash", "-c", recover], env=github, text=True, capture_output=True, timeout=60)
        assert ticked.returncode == 0, ticked.stdout + ticked.stderr
        assert not marker.exists()
        items = json.loads(Path(github["GH_STATE"]).read_text())["items"]
        if ending == "hold":
            # The hold also stops the next stage, on this tick and on a later one.
            subprocess.run(["bash", "-c", recover], env=github, check=True, capture_output=True, timeout=60)
            assert "ai:needs-human-decision" in items["1"]["labels"]
            assert not list((checkout / ".claude/worktrees").glob("*/dispatch.json"))
            assert len(list((tmp_path / "canned-state").glob("*calls.jsonl"))) == 1
        else:
            assert items["2"]["pr"]
    finally:
        release.touch()
        if pid is not None:
            wait_for(lambda: not alive(pid))
        if checkout.exists():
            wait_for(lambda: not any(alive(json.loads(path.read_text()).get("pid", 0)) for path in
                                     (checkout / ".claude/worktrees").glob("*/dispatch.json")))


def test_real_stage_fails_when_the_fixer_never_loads_the_skill(github, tmp_path):
    result = real_stage(github, tmp_path, "a", loads_skill=False)
    assert result.returncode == 1, result.stdout + result.stderr
    failures = [line for line in result.stdout.splitlines() if line.startswith("FAIL ")]
    assert len(failures) == 1 and "loaded the hygiene skill" in failures[0], result.stdout + result.stderr


# --- Helpers ---


def stage_command(stage, root):
    return {
        "l2-claude": ("l2-stubbed-tick.sh", ["claude", TARGET, str(root)]),
        "l2-codex": ("l2-stubbed-tick.sh", ["codex", TARGET, str(root)]),
        "l3": ("l3-real-engines.sh", ["a", TARGET, str(root)]),
        "second-account": ("second-account.sh", [TARGET, "1", str(root)]),
    }[stage]


def real_stage(env, tmp_path, fixture, loads_skill=True, probe="pass", release=None, ending=""):
    """Run L3 with canned engines that also leave a real session's evidence.

    ``probe`` is the setup outcome that the canned Claude route produces. With
    ``release``, a writer runs until that file exists, and ``ending`` happens
    to the stage while the writer is live.
    """
    canned_engines(tmp_path, loads_skill, probe, release)
    worktrees = Path(env["LADDER_WORK"], "l3-test-owner-ladder-target/checkout/.claude/worktrees")
    # The loop waits minutes between ticks when no engine is running. Ask for the
    # next tick on every poll instead, through the request that enqueue uses.
    nudge = worktrees / ".tick-state"
    act = {"hold": "gh issue edit 1 --add-label ai:needs-human-decision",
           "interrupt": 'kill -TERM "$PPID"'}.get(ending, ":")
    live = f"""until grep -q '"pid"' "{worktrees}/issue-1/dispatch.json" 2>/dev/null; do {shutil.which('sleep')} 0.2; done
{act}""" if release else ""
    executable(tmp_path / "bin/sleep", f"""#!/bin/sh
[ -d "{nudge}" ] && touch "{nudge}/wake-request"
{live}
exec {shutil.which('sleep')} 1
""")
    if ending == "timeout":
        env = {**env, "LADDER_L3_MAX_MINUTES": "0"}
    return subprocess.run(
        ["bash", str(ROOT / "validation/l3-real-engines.sh"), fixture, TARGET, env["INSTALL"]],
        env=env, text=True, capture_output=True, timeout=180,
    )


def canned_engines(tmp_path, loads_skill=True, probe="pass", release=None):
    canned = tmp_path / "canned"
    state = tmp_path / "canned-state"
    canned.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    shutil.copy(ROOT / "validation/stubs/writer.py", canned)
    # The canned probe denies `dontAsk` and runs `auto`.
    denied = {"pass": 'mode == "dontAsk"', "auto_failed": "True", "unmeasurable": "False"}[probe]
    for name in ("claude", "codex"):
        stub = (ROOT / f"validation/stubs/{name}.py").read_text().replace("@STATE_DIR@", str(state))
        assert name == "codex" or 'if mode == "dontAsk":' in stub
        (canned / f"{name}.py").write_text(stub.replace('if mode == "dontAsk":', f"if {denied}:"))
        executable(tmp_path / "bin" / name, f"#!{sys.executable}\n" + ENGINE.format(
            stub=canned / f"{name}.py", name=name, loads_skill=loads_skill, release=str(release or "")))


def configured_target(env, tmp_path):
    """Leave the checkout and the operator config that an L3 run leaves."""
    canned_engines(tmp_path)
    checkout = Path(env["LADDER_WORK"], "l3-test-owner-ladder-target/checkout")
    done = subprocess.run(["bash", "-euc", f"""
        export PR_PIPELINE_CONFIG={env["LADDER_WORK"]}/l3-operator/config.toml
        gh repo create {TARGET}
        gh repo clone {TARGET} seed
        git -C seed checkout -q -b trunk
        git -C seed commit -q --allow-empty -m "chore: seed"
        git -C seed push -q -u origin trunk
        gh repo clone {TARGET} {checkout}
        cd {checkout}
        setup() {{ bash {env["INSTALL"]}/skills/setup/setup.sh "$@"; }}
        setup labels {TARGET}
        setup probe {TARGET} --impl-engine claude --verify-tool true
        setup write-config {TARGET} --login test-owner --permission-mode auto --verify-tool true
    """], cwd=tmp_path, env=env, text=True, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    return checkout


def edit(path, change):
    state = json.loads(path.read_text())
    change(state)
    path.write_text(json.dumps(state))


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return pid > 0


def wait_for(condition, seconds=30):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.1)


def recorded_run(env):
    base = Path(env["LADDER_WORK"], "l3-test-owner-ladder-target")
    return next(base.glob("run-*")) / "observed", base / "checkout"


def stem(observed, engine, stage):
    found = [path for path in observed.glob(f"{engine}-*.launch.json")
             if (json.loads(path.read_text())["dispatch"] or {}).get("stage") == stage]
    assert len(found) == 1, found
    return str(found[0]).removesuffix(".launch.json")


def evidence(args):
    return subprocess.run(
        [sys.executable, str(ROOT / "validation/evidence.py"), *map(str, args)],
        text=True, capture_output=True, timeout=30,
    )


def accept(args):
    result = evidence(args)
    assert result.returncode == 0, result.stdout + result.stderr


def changed(args, path, old, new):
    """Check the evidence with one recorded fact changed. Restore the record."""
    original = path.read_text()
    assert old in original, f"{path.name} does not record {old}"
    path.write_text(original.replace(old, new))
    try:
        return evidence(args)
    finally:
        path.write_text(original)


def reject(args, path, old, new):
    result = changed(args, path, old, new)
    assert result.returncode == 1, f"accepted {path.name} with {old!r} -> {new!r}: {result.stdout}"
    assert result.stderr.startswith("invalid "), result.stderr


def permit(args, path, old, new):
    result = changed(args, path, old, new)
    assert result.returncode == 0, f"rejected {path.name} with {old!r} -> {new!r}: {result.stderr}"


def reject_corrupt_audits(checkout, log, install):
    check = ["audit", log, checkout, install]
    accept(check)
    original = log.read_text()
    source = {"cwd": str(checkout), "path": str(checkout / "AGENTS.md")}
    unrelated = {"cwd": str(checkout), "path": f"{install}/unrelated.py"}
    for text in ("", original + "truncated-json\n", original + json.dumps(source) + "\n",
                 json.dumps(unrelated) + "\n"):
        log.write_text(text)
        assert evidence(check).returncode == 1, text[-200:]
    log.unlink()
    assert evidence(check).returncode == 1


# The canned engine does the work. This adds what a real session's stream also
# holds: the skill load, a denied call whose `message` is text, and the
# commands that a Codex writer ran.
ENGINE = r'''
import json, os, shlex, subprocess, sys, time
if "{release}" and os.path.exists("dispatch.json"):
    while not os.path.exists("{release}"):
        time.sleep(0.1)
done = subprocess.run([sys.executable, "{stub}", *sys.argv[1:]], stdout=subprocess.PIPE, text=True)
if "--version" in sys.argv:
    print(done.stdout, end="")
    sys.exit(done.returncode)
stage = json.load(open("dispatch.json"))["stage"] if os.path.exists("dispatch.json") else ""
events = []
def tool(name, inputs, output):
    events.append({{"type": "assistant", "message": {{"content": [
        {{"type": "tool_use", "id": "skill-1", "name": name, "input": inputs}}]}}}})
    events.append({{"type": "user", "message": {{"content": [
        {{"type": "tool_result", "tool_use_id": "skill-1", "content": output, "is_error": False}}]}}}})
def command(text):
    ran = subprocess.run(text, shell=True, capture_output=True, text=True)
    # Codex records the shell that it ran the script with.
    text = shlex.join(["/bin/bash", "-lc", text])
    events.append({{"type": "item.completed", "item": {{"type": "command_execution", "command": text,
        "aggregated_output": ran.stdout + ran.stderr, "exit_code": ran.returncode, "status": "completed"}}}})
if "{name}" == "claude" and stage:
    events.append({{"type": "system", "subtype": "permission_denied", "message": "Permission denied"}})
    if stage == "fix" and {loads_skill}:
        tool("Skill", {{"skill": "pr-pipeline:review-response-hygiene"}}, "Launching skill")
if "{name}" == "codex" and stage in ("implement", "fix"):
    command("python3 checks.py")
    if stage == "fix":
        skill = "review-response-hygiene"
        command("cat .agents/skills/pr-pipeline-" + skill + "/" + skill + "/SKILL.md")
lines = done.stdout.splitlines()
at = next((i for i, line in enumerate(lines)
           if json.loads(line).get("type") in ("result", "turn.completed")), len(lines))
print("\n".join(lines[:at] + [json.dumps(event) for event in events] + lines[at:]))
sys.exit(done.returncode)
'''



def executable(path, text):
    path.write_text(text)
    path.chmod(0o755)


GH_DOUBLE = r'''
import fcntl, json, os, subprocess, sys
a = sys.argv[1:]
path = os.environ["GH_STATE"]
lock = open(path + ".lock", "w")
fcntl.flock(lock, fcntl.LOCK_EX)
OWNER, NAME = "test-owner", "ladder-target"
REPO = OWNER + "/" + NAME
state = json.load(open(path)) if os.path.exists(path) else {
    "exists": False, "default": "trunk", "labels": [], "items": {}, "comments": [], "next": 1}

def save():
    json.dump(state, open(path, "w"))

def flag(name, default=None):
    return a[a.index(name) + 1] if name in a else default

def flags(name):
    return [part for i, arg in enumerate(a) if arg == name for part in a[i + 1].split(",")]

def out(value):
    query = flag("--jq") or flag("-q")
    text = json.dumps(value)
    if query:
        text = subprocess.run(["jq", "-r", query], input=text, text=True,
                              capture_output=True, check=True).stdout
        sys.stdout.write(text)
    else:
        print(text)
    sys.exit(0)

def git(*args):
    return subprocess.run([os.environ["REAL_GIT"], "--git-dir", os.environ["GH_REMOTE"], *args],
                          text=True, capture_output=True, check=True).stdout.strip()

def body():
    if "--body-file" in a:
        name = flag("--body-file")
        return sys.stdin.read() if name == "-" else open(name).read()
    return flag("--body", "")

def relabel(item, add, remove=()):
    for name in add:
        if name not in item["labels"]:
            item["labels"].append(name)
            item["events"].append(name)
    item["labels"] = [name for name in item["labels"] if name not in remove]

def comment_node(entry):
    return {"id": "C%d" % entry["id"], "url": entry["url"], "body": entry["body"],
            "author": {"login": OWNER}, "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z", "lastEditedAt": None, "editor": None,
            "includesCreatedEdit": False}

def comments(number):
    return [comment_node(entry) for entry in state["comments"] if entry["item"] == number]

# The faulty controller sees the operator as every author. The check does not.
MISREAD = os.environ.get("GH_FAULT") == "author" and flag("--json") != "number,author"

def view(item):
    number = item["number"]
    result = {"number": number, "title": item["title"], "body": item["body"], "state": item["state"],
              "author": {"login": OWNER if MISREAD else item.get("author", OWNER)}, "labels": [{"name": n} for n in item["labels"]],
              "url": "https://github.com/%s/%s/%d" % (REPO, "pull" if item["pr"] else "issues", number),
              "comments": comments(number), "closedByPullRequestsReferences": [],
              "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-01T00:00:00Z"}
    if item["pr"]:
        head = git("rev-parse", "refs/heads/" + item["head"])
        result.update(
            headRefName=item["head"], baseRefName=item["base"], headRefOid=head,
            isCrossRepository=False, headRepositoryOwner={"login": OWNER},
            headRepository={"name": NAME, "nameWithOwner": REPO}, isDraft=False,
            statusCheckRollup=[], mergeable="MERGEABLE", reviews=[],
            closingIssuesReferences=[{"number": item["closes"],
                "repository": {"name": NAME, "owner": {"login": OWNER}, "nameWithOwner": REPO}}])
    else:
        result["closedByPullRequestsReferences"] = [
            {"number": pr["number"], "id": "ITEM%d" % pr["number"],
             "url": "https://github.com/%s/pull/%d" % (REPO, pr["number"]),
             "repository": {"name": NAME, "owner": {"login": OWNER}, "nameWithOwner": REPO}}
            for pr in state["items"].values() if pr["pr"] and pr["closes"] == number]
    return result

def items(kind):
    wanted = [i for i in state["items"].values() if i["pr"] == (kind == "pr")]
    if flag("--state", "open") != "all":
        wanted = [i for i in wanted if i["state"] == "OPEN"]
    for name in flags("--label"):
        wanted = [i for i in wanted if name in i["labels"]]
    if "--head" in a:
        wanted = [i for i in wanted if i["head"] == flag("--head")]
    return [view(i) for i in wanted]

def create(kind, **fields):
    number = state["next"]
    state["next"] += 1
    item = {"number": number, "title": flag("--title"), "body": body(), "state": "OPEN",
            "labels": [], "events": [], "pr": kind == "pr", **fields}
    relabel(item, flags("--label"))
    state["items"][str(number)] = item
    save()
    print("https://github.com/%s/%s/%d" % (REPO, "pull" if kind == "pr" else "issues", number))
    sys.exit(0)

def page(nodes):
    return {"totalCount": len(nodes), "nodes": nodes,
            "pageInfo": {"hasNextPage": False, "endCursor": "end" if nodes else None}}

if a == ["--version"]:
    print("gh version 2.75.0")
    sys.exit(0)
if a[:2] == ["auth", "status"]:
    sys.exit(0)
if a[:2] == ["repo", "view"]:
    if not state["exists"] or ("--json" in a and os.environ.get("GH_FAULT") == "default-branch"):
        sys.exit(1)
    out({"defaultBranchRef": {"name": state["default"]}, "nameWithOwner": REPO})
if a[:2] == ["repo", "create"]:
    state["exists"] = True
    save()
    sys.exit(0)
if a[:2] == ["repo", "edit"]:
    state["default"] = flag("--default-branch")
    git("symbolic-ref", "HEAD", "refs/heads/" + state["default"])
    save()
    sys.exit(0)
if a[:2] == ["repo", "clone"]:
    real = os.environ["REAL_GIT"]
    subprocess.run([real, "clone", "-q", os.environ["GH_REMOTE"], a[3]], check=True)
    subprocess.run([real, "-C", a[3], "remote", "set-url", "origin",
                    "https://github.com/%s.git" % REPO], check=True)
    sys.exit(0)
if a[:2] == ["label", "create"]:
    state["labels"].append(a[2])
    save()
    sys.exit(0)
if a[:2] == ["issue", "create"]:
    create("issue")
if a[:2] == ["pr", "create"]:
    text = body()
    closes = int(text.split("Closes #", 1)[1].split()[0])
    head, number = flag("--head"), state["next"]
    # GitHub serves every PR head as a ref; keep it on the branch.
    git("symbolic-ref", "refs/pull/%d/head" % number, "refs/heads/" + head)
    create("pr", head=head, base=flag("--base"), closes=closes)
# The number-only read is the controller's count of issues by any author.
if a[:2] == ["issue", "list"] and flag("--json") == "number" and os.environ.get("GH_FAULT") == "count":
    sys.exit(1)
if a[:2] in (["issue", "list"], ["pr", "list"]):
    out(items(a[0]))
if a[:2] in (["issue", "view"], ["pr", "view"]):
    out(view(state["items"][a[2]]))
if a[:2] in (["issue", "edit"], ["pr", "edit"]):
    item = state["items"][a[2]]
    relabel(item, flags("--add-label"), flags("--remove-label"))
    if "--body-file" in a or "--body" in a:
        item["body"] = body()
    save()
    sys.exit(0)
if a[:2] in (["issue", "comment"], ["pr", "comment"]):
    identity = len(state["comments"]) + 1
    url = "https://github.com/%s/issues/%s#issuecomment-%d" % (REPO, a[2], identity)
    state["comments"].append({"id": identity, "item": int(a[2]), "body": body(), "url": url})
    save()
    print(url)
    sys.exit(0)
if a[:2] == ["api", "user"]:
    out({"login": OWNER})
if a[0] == "api" and "/labels?" in a[1]:
    out([[{"name": name} for name in state["labels"]]])
if a[0] == "api" and a[1].endswith("/timeline"):
    item = state["items"][a[1].split("/")[-2]]
    out([{"event": "labeled", "label": {"name": name}} for name in item["events"]])
if a[0] == "api" and "/branches/" in a[1]:
    name = a[1].split("/branches/", 1)[1].replace("%2F", "/")
    out({"name": name, "protected": False, "commit": {"sha": git("rev-parse", "refs/heads/" + name)}})
if a[:2] == ["api", "graphql"]:
    values = dict(arg.split("=", 1) for arg in a if "=" in arg)
    query = values["query"]
    if "query AvailableIssues(" in query:
        if os.environ.get("GH_FAULT") == "queue":
            sys.exit(1)
        out(available_page([view(i) for i in state["items"].values()
                            if not i["pr"] and "ai:available" in i["labels"]
                            and view(i)["author"]["login"] == values["login"]]))
    if "query IssuePickup(" in query:
        out(issue_page(view(state["items"][values["number"]]), REPO))
    if "LABELED_EVENT" in query:
        item = state["items"][values["number"]]
        out(pickup_pages(item["number"], item["labels"], OWNER, item["state"]))
    if "query Source(" in query:
        kind = "pullRequest" if "pullRequest(number:" in query else "issue"
        item = state["items"][values["number"]]
        record = {**view(item), "id": "ITEM%d" % item["number"], "lastEditedAt": None, "editor": None,
                  "includesCreatedEdit": False, "repository": {"nameWithOwner": REPO},
                  "timelineItems": {"nodes": [], "filteredCount": 0}}
        out({"data": {"repository": {kind: record}}})
    if "query DiscussionPage(" in query:
        field = next(name for name in ("closingIssuesReferences", "reviewThreads", "reviews", "comments")
                     if name + "(first:" in query)
        number = int(values["id"].removeprefix("ITEM"))
        nodes = {"comments": comments(number),
                 "closingIssuesReferences": view(state["items"][str(number)]).get("closingIssuesReferences", []),
                 }.get(field, [])
        out({"data": {"node": {field: page(nodes)}}})
    if "--slurp" in a and ("comments(first:" in query or "reviews(first:" in query):
        field = "reviews" if "reviews(first:" in query else "comments"
        nodes = comments(int(values["number"])) if field == "comments" else []
        out([{"data": {"repository": {"pullRequest": {field: page(nodes)}}}}])
print("gh double: unhandled call " + json.dumps(a), file=sys.stderr)
sys.exit(1)
'''
