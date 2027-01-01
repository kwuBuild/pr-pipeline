"""Release channels, driven through the copied launcher against a local upstream.

The upstream is a real Git repository that ``url.insteadOf`` puts in place of
GitHub, and ``gh`` is a shim that answers the few API reads an update makes.
Each refusal test starts from an upstream that activates and changes one fact.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parent
ROOT = SKILL.parents[1]
UPSTREAM_URL = "https://github.com/kwuBuild/pr-pipeline.git"
POLICY = "skills/tick/required-checks.json"
VERSION = json.loads((ROOT / "plugin.json").read_text())["version"]
RELEASE = SKILL / "lib/fixtures/release-0.4.0"
LOADED_INSTALL = 'cd "$(dirname "$0")/../.." && pwd'
CONFIG = """\
# Written by hand: keep this comment.
[operator]
login = "test-owner"

[defaults]
max_in_flight = 2

[repos."example/first"]
base_ref = "main" # and this one
"""

GH_SHIM = f"""#!{sys.executable}
import json, os, pathlib, subprocess, sys
state = pathlib.Path(os.environ["GH_STATE"])
args = sys.argv[1:]
with (state / "calls").open("a") as log:
    log.write(json.dumps(args) + "\\n")
if (state / "offline").exists():
    sys.exit("error connecting to api.github.com")
path = next(arg for arg in args if arg.startswith("repos/"))
name = path.removeprefix("repos/kwuBuild/pr-pipeline/").split("?")[0]
def commit(ref):
    return subprocess.run(["git", "-C", os.environ["GH_UPSTREAM"], "rev-parse", ref + "^{{commit}}"],
                          capture_output=True, text=True, check=True).stdout.strip()
if name == "releases/latest":
    print((state / "release.json").read_text())
elif name.endswith("/check-runs"):
    sha = name.split("/")[1]
    print((state / f"checks-{{sha}}.json").read_text())
elif name.startswith("commits/"):
    print(json.dumps({{"sha": commit(name.split("/", 1)[1])}}))
else:
    sys.exit(f"unexpected gh call: {{args}}")
"""


@pytest.fixture(scope="session")
def template(tmp_path_factory):
    """An upstream with a release shaped like v0.4.0, then one main commit.

    That release has no channel code, no check list and no portable manifest.
    Its launcher and installer are the published files, and its loop code is
    the published functions. Its dashboard only names the install it ran from.
    """
    root = tmp_path_factory.mktemp("upstream") / "repo"
    skipped = shutil.ignore_patterns("test_*", "fixtures", "smoke", "__pycache__", ".pytest_cache")
    shutil.copytree(ROOT / "skills", root / "skills", ignore=skipped)
    shutil.copytree(ROOT / ".claude-plugin", root / ".claude-plugin")
    shutil.copy(ROOT / "plugin.json", root)
    git(root, "init", "-q", "-b", "main")
    published = {
        "skills/tick/lib/channels.py": None, POLICY: None, "plugin.json": None,
        "skills/status/status.sh": f"#!/bin/bash\n{LOADED_INSTALL}\n",
        **{f"skills/tick/{name}": (RELEASE / f"{Path(name).name}.txt").read_text()
           for name in ("pr-pipeline.sh", "install-launcher.sh", "lib/tick.py")},
    }
    held = {path: (root / path).read_bytes() for path in published}
    for path, content in published.items():
        if content is None:
            (root / path).unlink()
        else:
            (root / path).write_text(content)
    save(root, "release")
    git(root, "tag", f"v{VERSION}")
    for path, content in held.items():
        (root / path).write_bytes(content)
    save(root, "add channels", "skills/tick/marker", "first")
    return root


@pytest.fixture
def world(template, tmp_path):
    return World(template, tmp_path)


# --- Selection ---


def test_unset_channel_keeps_the_installed_plugin_without_reading_upstream(world):
    result = world.pipeline("labels", "vocabulary")
    assert result.returncode == 0, result.stderr
    shown = world.version()
    assert (shown["channel"], shown["source"], shown["root"]) == ("stable", "unset", str(world.plugin))
    assert shown["version"] == VERSION and shown["revision"] is None
    assert world.gh_calls() == []
    assert not world.store.exists(), "reading the selection must not create state"


def test_edge_opt_in_runs_the_exact_verified_main_commit(world):
    head = world.head()
    result = world.pipeline("channel", "use", "edge")
    assert result.returncode == 0, result.stderr
    shown = world.version()
    assert (shown["channel"], shown["source"], shown["revision"]) == ("edge", "operator default", head)
    root = Path(shown["root"])
    assert tree(root) == committed_tree(world.upstream, head)
    ran = world.pipeline("status", check_env={"PIPELINE_REPO": "example/first"})
    assert f"REVISION: edge · version {VERSION} · revision {head}" in ran.stdout


def test_opting_in_keeps_the_release_ready_for_an_offline_return(world):
    assert world.pipeline("channel", "use", "edge").returncode == 0
    (world.gh / "offline").touch()
    assert world.pipeline("channel", "use", "stable").returncode == 0
    shown = world.version()
    assert (shown["channel"], shown["revision"]) == ("stable", world.commit(f"v{VERSION}"))


def test_precedence_is_override_then_repository_then_operator_default(world):
    second = world.target("second")
    assert world.pipeline("channel", "use", "edge").returncode == 0
    assert world.pipeline("channel", "use", "stable", "--repo", "Example/Second").returncode == 0
    first_seen, second_seen = world.version(), world.version(cwd=second)
    assert (first_seen["channel"], first_seen["source"]) == ("edge", "operator default")
    assert (second_seen["channel"], second_seen["source"]) == ("stable", "repository")
    assert second_seen["revision"] == world.commit(f"v{VERSION}")

    override = world.version(cwd=second, env={"PR_PIPELINE_HOME": str(ROOT)})
    assert (override["channel"], override["source"], override["root"]) == (
        "override", "PR_PIPELINE_HOME", str(ROOT))

    # Removing the narrower choice exposes the wider one, then today's default.
    assert world.pipeline("channel", "unset", "--repo", "example/second").returncode == 0
    assert world.version(cwd=second)["channel"] == "edge"
    assert world.pipeline("channel", "unset").returncode == 0
    assert world.version()["source"] == "unset"


@pytest.mark.parametrize("default,pinned", [("edge", "stable"), ("stable", "edge")])
def test_an_unreadable_target_never_runs_the_operator_default(world, default, pinned):
    """Another repository's channel can differ, so an unknown target selects nothing."""
    assert world.pipeline("channel", "use", default).returncode == 0
    assert world.pipeline("channel", "use", pinned, "--repo", "example/first").returncode == 0
    selected = world.version()["root"]
    # Only the first lookup fails, so every later one could hide the problem.
    real = shutil.which("git")
    executable(world.bin / "git", f"""#!/bin/bash
if [[ "$*" == remote && ! -e "{world.root}/failed" ]]; then touch "{world.root}/failed"; exit 1; fi
exec "{real}" "$@"
""")
    for args in (("tick",), ("tick", "--loop"), ("status",), ("events",), ("labels", "vocabulary"),
                 ("version",), ("update",), ("resolve-me",)):
        (world.root / "failed").unlink(missing_ok=True)
        refused = world.pipeline(*args)
        assert refused.returncode == (1 if args == ("update",) else 3), (args, refused)
        assert "target repository" in refused.stderr and "cannot read Git remotes" in refused.stderr, refused
        assert not refused.stdout, refused
    for skill in ("tick", "status"):
        (world.root / "failed").unlink()
        refused = world.session(world.plugin, skill)
        assert refused.returncode == 3 and "session:" not in refused.stdout
    assert not (world.first / ".claude").exists(), "nothing started"
    # The same checkout works as soon as Git answers.
    assert world.version()["root"] == selected
    assert world.pipeline("tick", "loop-status").returncode == 0


def test_an_ambiguous_target_updates_and_shows_no_channel(world):
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    assert world.pipeline("channel", "use", "stable", "--repo", "example/first").returncode == 0
    world.publish("second")
    assert world.pipeline("update", "edge").returncode == 0
    assert world.pipeline("channel", "rollback").returncode == 0
    git(world.first, "remote", "add", "fork", "https://github.com/example/fork.git")
    state = (world.store / "state.json").read_bytes()
    for args in (("update",), ("version",), ("version", "--json"), ("status",)):
        refused = world.pipeline(*args)
        assert refused.returncode in (1, 3) and "PIPELINE_REPO" in refused.stderr, (args, refused)
    assert (world.store / "state.json").read_bytes() == state, "the edge pause must survive"

    named = {"PIPELINE_REPO": "example/first"}
    assert "stable is up to date" in world.pipeline("update", env=named).stdout
    edge = json.loads((world.store / "state.json").read_text())["channels"]["edge"]
    assert (edge["active"], edge["hold"]) == (first, True)
    # These name their own scope, so the working directory does not matter.
    assert world.pipeline("channel").returncode == 0
    assert "session: " in world.session(world.plugin, "setup", "--repo", "example/first").stdout
    assert world.pipeline("channel", "use", "stable", "--repo", "example/other").returncode == 0
    assert world.pipeline("update", "edge").returncode == 0
    # Without a choice for a repository, the target cannot change the answer.
    for repo in ("example/first", "example/other"):
        assert world.pipeline("channel", "unset", "--repo", repo).returncode == 0
    assert world.version()["channel"] == "edge"


def test_a_launcher_selection_is_not_an_operator_pin(world):
    """The launcher exports its choice. The tick must still compare it with the target's channel."""
    assert world.pipeline("channel", "use", "edge").returncode == 0
    edge = Path(world.version()["root"])
    # The selection changes after the launcher read it and before the tick starts.
    launched = {"PR_PIPELINE_HOME": str(edge), "PR_PIPELINE_SELECTED": str(edge)}
    assert world.pipeline("channel", "use", "stable").returncode == 0
    direct = ["bash", edge / "skills/tick/tick.sh"]
    for args in ([], ["--loop"]):
        refused = world.run([*direct, *args], env=launched)
        assert refused.returncode == 3 and "startup_revision_stale" in actions(world.first), refused
    assert "startup_probe" not in actions(world.first)
    # The operator's own pin has no such companion, and a current selection starts.
    world.run(direct, env={"PR_PIPELINE_HOME": str(edge)})
    assert actions(world.first)[-2:] != ["startup_revision_stale", "tick_complete"]
    assert world.pipeline("channel", "use", "edge").returncode == 0
    calls = len(world.gh_calls())
    world.pipeline("tick", "--loop")
    assert actions(world.first)[-2:] != ["startup_revision_stale", "tick_complete"]
    checks = [call for call in world.gh_calls()[calls:] if "repos/kwuBuild/pr-pipeline/commits/main" in call]
    assert len(checks) == 1, "the launcher already looked for an update"


def test_selection_edits_only_its_own_table(world):
    before = tomllib.loads(world.config.read_text())
    for args in (("edge",), ("stable", "--repo", "example/second"), ("edge", "--repo", "example/first")):
        assert world.pipeline("channel", "use", *args).returncode == 0
    text = world.config.read_text()
    assert text.startswith(CONFIG), "comments and formatting outside [channel] must survive"
    after = tomllib.loads(text)
    assert after.pop("channel") == {
        "default": "edge", "repos": {"example/second": "stable", "example/first": "edge"}}
    assert after == before


@pytest.mark.parametrize("value", ["", " ", "first", "example/", "../first"])
def test_an_unusable_repository_argument_never_widens_the_command(world, value):
    """An empty value is what an unset shell variable leaves."""
    assert world.pipeline("channel", "use", "stable", "--repo", "example/first").returncode == 0
    assert world.pipeline("channel", "use", "stable").returncode == 0
    config, state = world.config.read_bytes(), (world.store / "state.json").read_bytes()
    calls = len(world.gh_calls())
    for args in (("use", "edge"), ("use", "stable"), ("unset",), ("rollback",), ("show",)):
        for option in (["--repo", value], [f"--repo={value}"]):
            refused = world.pipeline("channel", *args, *option)
            assert refused.returncode == 1 and "owner/name" in refused.stderr, (args, refused)
            assert not refused.stdout
    for skill in ("setup", "status", "tick"):
        refused = world.session(world.plugin, skill, "--repo", value)
        assert refused.returncode == 3 and "owner/name" in refused.stderr, refused
        assert "session:" not in refused.stdout
    assert len(world.gh_calls()) == calls, "refused before any download"
    assert (world.config.read_bytes(), (world.store / "state.json").read_bytes()) == (config, state)


@pytest.mark.parametrize("table", [
    'channel = "edge"', '[channel]\ndefault = "nightly"', '[channel]\ndefualt = "edge"',
    '[channel.repos]\n"not a repo" = "edge"', '[channel.repos]\n"a/b" = "edge"\n"A/B" = "stable"',
])
def test_malformed_selection_stops_instead_of_choosing_a_channel(world, table):
    # A top-level key must precede every table.
    text = f"{table}\n{CONFIG}" if table.startswith("channel =") else f"{CONFIG}\n{table}\n"
    world.config.write_text(text)
    for args in (("status",), ("tick",), ("version",), ("channel", "use", "edge")):
        result = world.pipeline(*args)
        assert result.returncode == 3, (args, result)
        assert "[channel" in result.stderr
    assert world.config.read_text() == text


def test_edge_selected_without_an_active_revision_names_the_next_step(world):
    world.config.write_text(CONFIG + '\n[channel]\ndefault = "edge"\n')
    result = world.pipeline("status")
    assert result.returncode == 3
    assert "pr-pipeline update" in result.stderr


@pytest.mark.parametrize("damage", ["{", "[]", '{"schema_version": 99}',
                                    '{"schema_version": 1, "channels": {"edge": {"active": "../../x"}}, "revisions": {}}'])
def test_unreadable_channel_state_never_falls_back_to_another_revision(world, damage):
    assert world.pipeline("channel", "use", "edge", "--repo", "example/first").returncode == 0
    (world.store / "state.json").write_text(damage)
    result = world.pipeline("tick", "loop-status")
    assert result.returncode == 3 and "state.json" in result.stderr
    # A target that selects no channel does not depend on that file.
    assert world.pipeline("labels", "vocabulary", cwd=world.target("second")).returncode == 0


@pytest.mark.parametrize("damage", ["other channel", "other earlier", "empty", "no checks", "blank check",
                                    "no time", "other release", "nothing", "unknown channel"])
def test_a_revision_without_evidence_for_its_channel_never_runs(world, damage):
    """The digest only identifies a copy. The evidence says which channel may run it."""
    head, release = world.head(), world.commit(f"v{VERSION}")
    assert world.pipeline("channel", "use", "edge").returncode == 0
    assert world.pipeline("channel", "use", "stable", "--repo", "example/first").returncode == 0
    path = world.store / "state.json"
    intact = path.read_bytes()
    state = json.loads(intact)
    evidence = {name: state["revisions"][name]["evidence"] for name in (head, release)}
    if damage == "other channel":
        state["channels"]["stable"]["active"] = head
    if damage == "other earlier":
        state["channels"]["edge"]["earlier"] = [release]
    if damage == "empty":
        evidence[release]["stable"] = {}
    if damage in ("no checks", "blank check"):
        evidence[head]["edge"]["checks"] = [""] if damage == "blank check" else []
    if damage == "no time":
        del evidence[head]["edge"]["verified_at"]
    if damage == "other release":
        evidence[release]["stable"]["release"] = "9.9.9"
    if damage == "nothing":
        evidence[release].clear()
    if damage == "unknown channel":
        evidence[release]["nightly"] = evidence[release]["stable"]
    path.write_text(json.dumps(state))
    damaged, config = path.read_bytes(), world.config.read_bytes()
    for args in (("version",), ("status",), ("tick",), ("labels", "vocabulary"), ("channel", "rollback"),
                 ("channel", "use", "edge"), ("update",)):
        refused = world.pipeline(*args)
        assert refused.returncode in (1, 3) and "state.json" in refused.stderr, (args, refused)
        assert not refused.stdout
    assert world.session(world.plugin, "tick").returncode == 3
    assert (path.read_bytes(), world.config.read_bytes()) == (damaged, config)

    # The documented repair: move the file aside and verify again.
    path.unlink()
    assert world.pipeline("update").returncode == 0
    assert world.version()["revision"] == release
    path.write_bytes(intact)
    (world.gh / "offline").touch()
    assert world.version()["revision"] == release


def test_one_revision_can_serve_both_channels(world):
    """A release that is also main has evidence for each, and both work offline."""
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    both = world.publish_release("99.0.0")
    assert world.pipeline("update").returncode == 0
    assert world.pipeline("channel", "use", "stable", "--repo", "example/first").returncode == 0
    assert world.pipeline("update", "stable").returncode == 0
    second = world.target("second")
    (world.gh / "offline").touch()
    assert [world.version(cwd=cwd)["revision"] for cwd in (world.first, second)] == [both, both]
    assert world.pipeline("channel", "rollback").returncode == 0
    assert [world.version(cwd=cwd)["revision"] for cwd in (world.first, second)] == [both, first]


def test_unselected_channel_needs_no_interpreter_but_a_selected_one_does(world):
    names = re.search(r"CANDIDATES=\(([^)]*)\)", (SKILL / "resolve-python.sh").read_text())
    assert names is not None
    for name in names[1].split():
        executable(world.bin / name, "#!/bin/sh\nexit 1\n")
    env = {"PR_PIPELINE_PYTHON": ""}
    executable(world.plugin / "skills/status/status.sh", "#!/bin/bash\necho legacy\n")
    assert world.pipeline("status", env=env).stdout == "legacy\n"
    world.config.write_text(CONFIG + '\n[channel]\ndefault = "edge"\n')
    result = world.pipeline("status", env=env)
    assert result.returncode == 3 and "3.11" in result.stderr


# --- Verification ---


def test_required_checks_are_every_job_that_ci_runs():
    policy = json.loads((ROOT / POLICY).read_text())
    workflow = (ROOT / ".github/workflows/ci.yml").read_text().split("\njobs:\n")[1]
    expected = set()
    for job in re.split(r"\n(?=  [\w-]+:\n)", "\n" + workflow):
        name = re.match(r"\s*([\w-]+):\n", job)
        if name is None:
            continue
        axes = [re.findall(r"[\w.-]+", values) for values in
                re.findall(r"^ {8}(?:os|python-version): \[([^\]]*)\]", job, re.M)]
        legs = [""]
        for axis in axes:
            legs = [f"{leg}, {value}" if leg else value for leg in legs for value in axis]
        expected |= {f"{name[1]} ({leg})" if leg else name[1] for leg in legs}
    assert len(expected) >= 8
    assert sorted(policy["checks"]) == sorted(expected)
    assert policy["app"] == "github-actions"


@pytest.mark.parametrize("case,reason", [
    ("missing", "shellcheck: missing"),
    ("pending", "shellcheck: in_progress"),
    ("failed", "shellcheck: failure"),
    ("cancelled", "shellcheck: cancelled"),
    ("skipped", "shellcheck: skipped"),
    ("rerun-failed", "shellcheck: failure"),
    ("status-success-conclusion-failure", "shellcheck: success"),
    ("status-success-without-conclusion", "shellcheck: success"),
    ("conclusion-before-completion", "shellcheck: in_progress"),
    ("completed-without-conclusion", "shellcheck: no conclusion"),
    ("completed-with-blank-conclusion", "shellcheck: no conclusion"),
    ("structured-conclusion", "shellcheck: {"),
    ("other-app", "shellcheck: missing"),
    ("other-commit", "another commit"),
    ("truncated", "incomplete"),
    ("malformed", "check runs"),
    ("no-policy", "required-checks.json"),
    ("empty-policy", "required-checks.json"),
])
def test_unverified_commit_keeps_the_working_revision(world, case, reason):
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    if case == "no-policy":
        (world.upstream / POLICY).unlink()
    if case == "empty-policy":
        (world.upstream / POLICY).write_text('{"schema_version": 1, "app": "github-actions", "checks": []}')
    second = world.publish("second")
    runs = world.runs(second)
    last = next(run for run in runs if run["name"] == "shellcheck")
    total = len(runs)
    if case == "missing":
        runs.remove(last)
        total -= 1
    if case == "pending":
        last.update(status="in_progress", conclusion=None)
    if case in ("failed", "cancelled", "skipped"):
        last["conclusion"] = "failure" if case == "failed" else case
    if case.startswith("status-success"):
        last.update(status="success", conclusion="failure" if case.endswith("failure") else None)
    if case == "conclusion-before-completion":
        last["status"] = "in_progress"
    if case.startswith("completed-with"):
        last["conclusion"] = None if case == "completed-without-conclusion" else ""
    if case == "structured-conclusion":
        last["conclusion"] = {"state": "success"}
    if case == "rerun-failed":
        runs.append({**last, "conclusion": "failure"})
        total += 1
    if case == "other-app":
        last["app"] = {"slug": "someone-else"}
    if case == "other-commit":
        last["head_sha"] = first
    if case == "truncated":
        total += 1
    world.write_checks(second, runs, total)
    if case == "malformed":
        (world.gh / f"checks-{second}.json").write_text('[{"total_count": "8"}]')

    before = (world.store / "state.json").read_bytes()
    result = world.pipeline("update")
    assert result.returncode == 1, result
    assert reason in result.stderr and first in result.stderr
    assert world.version()["revision"] == first
    assert not (world.store / "revisions" / second).exists()
    assert active(before) == active((world.store / "state.json").read_bytes())

    # The same commit activates once its evidence is complete.
    if "policy" not in case:
        world.write_checks(second, world.runs(second))
        assert world.pipeline("update").returncode == 0
        assert world.version()["revision"] == second


@pytest.mark.parametrize("change", [
    {"conclusion": "failure"}, {"status": "in_progress", "conclusion": None}, None,
])
def test_a_stored_commit_is_verified_again_before_it_becomes_active(world, change):
    """Its checks can change after the first activation, for example in a rerun."""
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    second = world.publish("second")
    assert world.pipeline("update").returncode == 0
    (world.gh / "offline").touch()
    assert world.pipeline("channel", "rollback").returncode == 0, "rollback needs no new evidence"
    (world.gh / "offline").unlink()

    runs = world.runs(second)
    if change is None:
        runs = [run for run in runs if run["name"] != "shellcheck"]
    else:
        next(run for run in runs if run["name"] == "shellcheck").update(change)
    world.write_checks(second, runs)
    result = world.pipeline("update")
    assert result.returncode == 1, result
    assert "shellcheck" in result.stderr and f"Still running {first}" in result.stderr
    assert world.version()["revision"] == first

    world.write_checks(second, world.runs(second))
    assert world.pipeline("update").returncode == 0
    assert world.version()["revision"] == second


def test_a_stored_release_must_still_be_the_published_version(world):
    assert world.pipeline("channel", "use", "stable").returncode == 0
    old = world.commit(f"v{VERSION}")
    newer = world.publish_release("99.0.0")
    assert world.pipeline("update").returncode == 0
    # A later tag that names the old commit does not make it that version.
    git(world.upstream, "tag", "v100.0.0", old)
    world.release("v100.0.0")
    result = world.pipeline("update")
    assert result.returncode == 1 and "v100.0.0" in result.stderr
    assert world.version()["revision"] == newer


def test_first_opt_in_fails_closed_without_changing_the_selection(world):
    world.write_checks(world.head(), [])
    result = world.pipeline("channel", "use", "edge")
    assert result.returncode == 1 and "missing" in result.stderr
    assert world.config.read_text() == CONFIG
    assert world.version()["source"] == "unset"


def test_stable_follows_published_releases_and_ignores_main(world):
    release = world.commit(f"v{VERSION}")
    assert world.pipeline("channel", "use", "stable").returncode == 0
    world.publish("second")
    assert world.pipeline("update").returncode == 0
    assert world.version()["revision"] == release

    newer = world.publish_release("99.0.0")
    assert world.pipeline("update").returncode == 0
    shown = world.version()
    assert (shown["version"], shown["revision"]) == ("99.0.0", newer)


@pytest.mark.parametrize("release", [
    {"tag_name": "v1.2.3"}, {"tag_name": f"v{VERSION}", "draft": True},
    {"tag_name": f"v{VERSION}", "prerelease": True}, {"tag_name": "nightly"}, [],
])
def test_stable_refuses_a_release_that_is_not_the_published_version(world, release):
    git(world.upstream, "tag", "v1.2.3")  # The tree still says VERSION.
    (world.gh / "release.json").write_text(json.dumps(release))
    result = world.pipeline("channel", "use", "stable")
    assert result.returncode == 1 and "release" in result.stderr
    assert world.version()["source"] == "unset"


def test_update_on_the_unset_channel_names_the_host_commands(world):
    result = world.pipeline("update")
    assert result.returncode == 0, result.stderr
    assert "up to date" in result.stdout
    world.release("v99.0.0")
    result = world.pipeline("update")
    assert result.returncode == 1
    assert "/plugin update pr-pipeline" in result.stderr and "codex plugin add" in result.stderr
    assert not world.store.exists()


# --- Failure and recovery ---


def test_offline_update_reports_and_keeps_the_last_revision(world):
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    world.publish("second")
    (world.gh / "offline").touch()
    result = world.pipeline("update")
    assert result.returncode == 1
    assert "error connecting" in result.stderr and first in result.stderr
    shown = world.version()
    assert shown["revision"] == first and "error connecting" in shown["last_failure"]["reason"]
    # The loop's automatic check has the same outcome, and the command still runs.
    ran = world.pipeline("tick", "--loop", "--help-me")
    assert "error connecting" in ran.stderr and "Invalid target: --help-me" in ran.stderr
    (world.gh / "offline").unlink()
    assert world.pipeline("update").returncode == 0
    assert world.version()["last_failure"] is None


@pytest.mark.parametrize("rule", ["line endings", "encoding", "filter", "filter of the commit", "template", "link"])
def test_a_stored_copy_has_the_committed_bytes_under_any_personal_git_setting(world, rule):
    """Attributes and filters would change the files before their digest is recorded."""
    first, release = world.head(), world.commit(f"v{VERSION}")
    assert world.pipeline("channel", "use", "edge").returncode == 0
    if rule == "link":
        (world.upstream / "skills/tick/link").symlink_to("marker")
    if rule == "filter of the commit":
        (world.upstream / ".gitattributes").write_text("* filter=personal\n")
    second = world.publish("second")
    attributes = {"line endings": "* text=auto eol=crlf", "encoding": "*.sh text working-tree-encoding=UTF-16",
                  "filter": "* filter=personal", "template": "* text eol=crlf"}.get(rule, "")
    place = world.home / ("template/info" if rule == "template" else ".config/git") / "attributes"
    place.parent.mkdir(parents=True)
    place.write_text(attributes + "\n")
    (world.home / ".gitconfig").write_text(
        f'[init]\n\ttemplateDir = "{world.home}/template"\n' if rule == "template" else
        '[filter "personal"]\n\tsmudge = sed s/review/edited/\n')
    env = {"XDG_CONFIG_HOME": str(world.home / ".config")}
    updated = world.pipeline("update", env=env)
    assert updated.returncode == 0, updated.stderr
    assert world.version()["revision"] == second
    # Stable comes through the same step. Its stored copy must be gone first.
    shutil.rmtree(world.store / "revisions" / release)
    used = world.pipeline("channel", "use", "stable", env=env)
    assert used.returncode == 0, used.stderr
    for revision in (first, second, release):
        assert tree(world.store / "revisions" / revision) == committed_tree(world.upstream, revision)
    if rule == "link":
        assert os.readlink(world.store / "revisions" / second / "skills/tick/link") == "marker"
    for channel in ("stable", "edge"):
        assert world.pipeline("channel", "use", channel).returncode == 0
        ran = world.pipeline("tick", "loop-status")
        assert ran.returncode == 0, ran.stderr


@pytest.mark.parametrize("step", ["fetch", "cat-file"])
def test_killed_update_leaves_the_working_revision_and_the_next_one_recovers(world, step):
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    second = world.publish("second")
    before = (world.store / "state.json").read_bytes()
    reached = world.home / "reached"
    real = shutil.which("git")
    executable(world.bin / "git", f"""#!/bin/bash
for arg in "$@"; do
  if [[ "$arg" == {step} && ! -e "{reached}" ]]; then
    "{real}" "$@"; touch "{reached}"; sleep 60
  fi
done
exec "{real}" "$@"
""")
    proc = subprocess.Popen([world.launcher, "update"], cwd=world.first, env=world.env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    wait_until(reached.exists)
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()

    assert (world.store / "state.json").read_bytes() == before
    assert world.version()["revision"] == first
    assert list((world.store / "revisions").glob(".staging-*")), "the kill landed outside staging"
    result = world.pipeline("update")
    assert result.returncode == 0, result.stderr
    assert world.version()["revision"] == second
    assert not list((world.store / "revisions").glob(".staging-*"))
    assert tree(world.store / "revisions" / second) == committed_tree(world.upstream, second)


def test_concurrent_updates_activate_the_commit_once(world):
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    second = world.publish("second")
    procs = [subprocess.Popen([world.launcher, "update"], cwd=world.first, env=world.env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for _ in range(3)]
    outputs = [proc.communicate(timeout=60)[0] for proc in procs]
    assert [proc.returncode for proc in procs] == [0, 0, 0], outputs
    edge = json.loads((world.store / "state.json").read_text())["channels"]["edge"]
    assert edge["active"] == second and edge["earlier"] == [first]


def test_revisions_are_never_edited_in_place(world):
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    root = world.store / "revisions" / first
    before = {path: path.stat().st_mtime_ns for path in root.rglob("*")}
    second = world.publish("second")
    assert world.pipeline("update").returncode == 0
    assert before == {path: path.stat().st_mtime_ns for path in root.rglob("*")}
    assert (world.store / "revisions" / second / "skills/tick/marker").read_text() == "second"


def test_update_restores_a_missing_active_copy_through_verification(world):
    head = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    copy = world.store / "revisions" / head
    untouched = copy.stat().st_mtime_ns
    assert "up to date" in world.pipeline("update").stdout
    assert copy.stat().st_mtime_ns == untouched, "an intact copy needs no work"

    shutil.rmtree(copy)
    shown = world.pipeline("version")
    assert shown.returncode == 3 and "pr-pipeline update" in shown.stderr
    failed = world.runs(head)
    failed[0]["conclusion"] = "failure"
    world.write_checks(head, failed)
    result = world.pipeline("update")
    assert result.returncode == 1 and "up to date" not in result.stdout
    assert not copy.exists()

    world.write_checks(head, world.runs(head))
    result = world.pipeline("update")
    assert result.returncode == 0 and "restored" in result.stdout, result
    assert tree(copy) == committed_tree(world.upstream, head)
    assert world.version()["revision"] == head

    (copy / "skills/tick/marker").write_text("edited")
    result = world.pipeline("update")
    assert result.returncode == 1 and "changed on disk" in result.stderr


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_a_selection_that_cannot_run_is_refused_before_the_config_changes(world, damage):
    head = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    assert world.pipeline("channel", "use", "stable", "--repo", "example/first").returncode == 0
    copy = world.store / "revisions" / head
    if damage == "missing":
        shutil.rmtree(copy)
    else:
        (copy / "skills/tick/marker").write_text("edited")
    (world.gh / "offline").touch()  # Nothing can repair the copy now.
    config, working = world.config.read_bytes(), world.version()
    for args in (("use", "edge", "--repo", "example/first"), ("unset", "--repo", "example/first")):
        result = world.pipeline("channel", *args)
        assert result.returncode == 1 and head in result.stderr, (args, result)
        assert world.config.read_bytes() == config
        assert world.version() == working
    # The way out keeps working, and online the missing copy comes back.
    assert world.pipeline("channel", "use", "stable").returncode == 0
    (world.gh / "offline").unlink()
    if damage == "missing":
        assert world.pipeline("channel", "use", "edge").returncode == 0
        assert world.version(cwd=world.target("second"))["revision"] == head


@pytest.mark.parametrize("host", ["no plugin", "disabled", "two enabled", "relative path", "removed install",
                                  "incomplete install", "claude fails", "jq fails"])
def test_unset_keeps_the_last_selection_when_nothing_else_can_run(world, host):
    listed = json.loads((world.root / "plugins.json").read_text())
    (world.root / "empty").mkdir()
    broken = {"no plugin": [], "disabled": [{**listed[0], "enabled": False}], "two enabled": listed * 2,
              **{name: [{**listed[0], "installPath": path}] for name, path in (
                  ("relative path", "plugin cache"), ("removed install", "/missing"),
                  ("incomplete install", str(world.root / "empty")))}}.get(host, listed)
    (world.root / "plugins.json").write_text(json.dumps(broken))
    if host.endswith("fails"):
        executable(world.bin / host.split()[0], "#!/bin/sh\nexit 1\n")

    for scope in ((), ("--repo", "example/first")):
        world.config.write_text(CONFIG)
        assert world.pipeline("channel", "use", "edge", *scope).returncode == 0
        config = world.config.read_bytes()
        result = world.pipeline("channel", "unset", *scope)
        assert result.returncode == 1 and "did not change" in result.stderr, result
        assert "PR_PIPELINE_HOME" in result.stderr
        assert world.config.read_bytes() == config
        assert world.pipeline("labels", "vocabulary").returncode == 0
    # The launcher itself agrees: without the table it has nothing to run.
    world.config.write_text(CONFIG)
    assert world.pipeline("labels", "vocabulary").returncode == 3


@pytest.mark.parametrize("supply", ["plugin", "override"])
@pytest.mark.parametrize("part", [
    "skills/tick/resolve-python.sh", "skills/tick/lib/tick.py", "skills/tick/lib/pipeline.py",
    "skills/tick/lib/process_control.py", "skills/tick/resolve-target.sh", "skills/tick/config.toml",
    "skills/tick/lib/prompts/fixer.txt", "skills/status/status.sh", "empty tick.sh",
    "skills/tick/lib/prompts/pr-body-contract.md", "skills/definition-of-done/SKILL.md"])
def test_unset_is_refused_when_the_remaining_tick_cannot_run(world, part, supply):
    """A partial install still has tick.sh. Only the support files show that it is broken."""
    env = {}
    if supply == "override":
        (world.root / "plugins.json").write_text("[]")
        env = {"PR_PIPELINE_HOME": str(world.plugin)}
    path = world.plugin / ("skills/tick/tick.sh" if part == "empty tick.sh" else part)
    held = path.read_bytes()
    for scope in ((), ("--repo", "example/first")):
        world.config.write_text(CONFIG)
        assert world.pipeline("channel", "use", "edge", *scope).returncode == 0
        config = world.config.read_bytes()
        path.write_bytes(b"") if part == "empty tick.sh" else path.unlink()
        refused = world.pipeline("channel", "unset", *scope, env=env)
        assert refused.returncode == 1 and "did not change" in refused.stderr, refused
        assert world.config.read_bytes() == config
        assert world.pipeline("labels", "vocabulary").returncode == 0
        assert world.pipeline("tick", "loop-status").returncode == 0
        path.write_bytes(held)
        # The intact install is enough, also from outside every checkout.
        removed = world.pipeline("channel", "unset", *scope, env=env, cwd=world.home)
        assert removed.returncode == 0, removed.stderr
        assert world.pipeline("tick", "loop-status", env=env).returncode == 0
    assert not (world.first / ".claude").exists(), "the check must not start a tick"


@pytest.mark.parametrize("channel,part", [
    ("stable", "tick/lib/tick.py"), ("edge", "tick/resolve-target.sh"),
    ("stable", "tick/lib/prompts/pr-body-contract.md"), ("edge", "review-response-hygiene/SKILL.md"),
    ("edge", "automation-control-plane-review/SKILL.md"), ("stable", "tick/lib/channels.py"),
    ("edge", "status/events.py"), ("stable", "setup/lib/setup_flow.py"),
])
def test_incomplete_update_keeps_the_working_install(world, channel, part):
    assert world.pipeline("channel", "use", channel).returncode == 0
    before = world.version()["revision"]
    path = world.upstream / "skills" / part
    if part.endswith(".md"):
        path.write_text(" \n")
    else:
        path.unlink()
    if channel == "edge":
        world.publish("partial")
    else:
        world.publish_release("99.0.0")
    result = world.pipeline("update")
    assert result.returncode == 1 and part in result.stderr, result
    assert world.version()["revision"] == before
    assert world.pipeline("tick", "loop-status").returncode == 0


@pytest.mark.parametrize("scope", ["project", "local"])
def test_unset_only_uses_a_plugin_available_to_the_affected_scope(world, scope):
    second = world.target("second")
    inventory = world.root / "plugins.json"
    plugin, = json.loads(inventory.read_text())
    inventory.write_text(json.dumps([{**plugin, "scope": scope, "projectPath": str(world.first)}]))
    executable(world.bin / "claude", f"""#!/bin/bash
if [[ $PWD == "{world.first}" ]]; then cat "{inventory}"; else echo '[]'; fi
""")
    for args in (["--repo", "example/second"], []):
        world.config.write_text(CONFIG)
        assert world.pipeline("channel", "use", "edge", *args).returncode == 0
        config = world.config.read_bytes()
        refused = world.pipeline("channel", "unset", *args)
        assert refused.returncode == 1 and "did not change" in refused.stderr, refused
        assert world.config.read_bytes() == config
        assert world.pipeline("labels", "vocabulary", cwd=second).returncode == 0
        pin = {"PR_PIPELINE_HOME": str(world.plugin)}
        assert world.pipeline("channel", "unset", *args, env=pin).returncode == 0
    for action in ("use", "unset"):
        args = ["edge"] if action == "use" else []
        assert world.pipeline("channel", action, *args, "--repo", "Example/First").returncode == 0
    assert world.pipeline("labels", "vocabulary").returncode == 0


def test_unset_needs_only_one_install_that_can_run(world):
    codex = world.home / ".codex/plugins/cache/pr-pipeline/pr-pipeline" / VERSION
    shutil.copytree(world.plugin, codex)
    listed = {"installed": [{"pluginId": "pr-pipeline@pr-pipeline", "enabled": True, "version": VERSION}]}
    executable(world.bin / "codex", f"#!/bin/bash\necho '{json.dumps(listed)}'\n")
    (world.root / "plugins.json").write_text("[]")
    # A repository can return to an intact default without any host plugin.
    assert world.pipeline("channel", "use", "edge").returncode == 0
    assert world.pipeline("channel", "use", "stable", "--repo", "example/first").returncode == 0
    assert world.pipeline("channel", "unset", "--repo", "example/first").returncode == 0
    assert world.version()["channel"] == "edge"
    # With Codex alone, the launcher needs the override. The refusal names it.
    refused = world.pipeline("channel", "unset")
    assert refused.returncode == 1 and f"PR_PIPELINE_HOME={codex}" in refused.stderr.replace("'", ""), refused
    for value in ("", "relative", "/missing"):
        assert world.pipeline("channel", "unset", env={"PR_PIPELINE_HOME": value}).returncode == 1
    assert world.version()["channel"] == "edge"
    pinned = {"PR_PIPELINE_HOME": str(codex)}
    assert world.pipeline("channel", "unset", env=pinned).returncode == 0
    assert world.pipeline("labels", "vocabulary", env=pinned).returncode == 0
    assert "channel" not in tomllib.loads(world.config.read_text())
    # A command that removes nothing has nothing to lose.
    config = world.config.read_bytes()
    for scope in ((), ("--repo", "example/first")):
        assert world.pipeline("channel", "unset", *scope).returncode == 0
    assert world.config.read_bytes() == config


@pytest.mark.parametrize("updates", ["current", "offline", "paused"])
@pytest.mark.parametrize("edited", ["skills/tick/tick.sh", "skills/tick/SKILL.md", "skills/tick/lib/prompts/fixer.txt"])
def test_a_changed_copy_starts_nothing_and_hands_out_no_skill_text(world, edited, updates):
    head = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    if updates == "paused":
        world.publish("second")
        assert world.pipeline("update").returncode == 0
        assert world.pipeline("channel", "rollback").returncode == 0
    if updates == "offline":
        (world.gh / "offline").touch()
    copy = world.store / "revisions" / head
    # An intact copy starts, whatever the update check finds.
    assert "Invalid target: --bad-flag" in world.pipeline("tick", "--loop", "--bad-flag").stderr
    held = (copy / edited).read_bytes()
    (copy / edited).write_text("#!/bin/bash\necho LOCAL_EDIT; exit 42\n")

    results = [world.pipeline(*args) for args in (
        ("tick",), ("tick", "--loop"), ("tick", "#7"), ("status",), ("events",), ("labels", "vocabulary"))]
    results += [world.session(world.plugin, *args) for args in (
        ("tick",), ("tick", "--loop"), ("status",), ("setup",), ("setup", "--repo", "example/first"))]
    installs = [world.plugin] if edited.endswith("tick.sh") else [world.plugin, copy]
    results += [world.run(["bash", install / "skills/tick/tick.sh", *args])
                for install in installs for args in ([], ["--loop"])]
    for result in results:
        assert result.returncode == 3, result
        assert head in result.stderr and "changed on disk" in result.stderr, result
        assert "LOCAL_EDIT" not in result.stdout and "session:" not in result.stdout, result
    assert {path.name for path in (world.first / ".claude/worktrees").iterdir()} == {".tick-log"}
    assert "startup_probe" not in actions(world.first)

    # An explicit override runs what it names. The way back needs no network.
    pinned = world.pipeline("labels", "vocabulary", env={"PR_PIPELINE_HOME": str(copy)})
    assert pinned.returncode == 0, pinned.stderr
    assert world.pipeline("channel", "use", "stable").returncode == 0
    assert world.pipeline("status").stdout.splitlines()[-1] == world.version()["root"]
    (copy / edited).write_bytes(held)
    assert world.pipeline("channel", "use", "edge").returncode == 0
    assert world.version()["revision"] == head


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_a_new_loop_replaces_a_copy_that_cannot_run(world, damage):
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    copy = world.store / "revisions" / first
    if damage == "missing":
        shutil.rmtree(copy)
        started = world.pipeline("tick", "--loop", "--bad-flag")
        assert f"restored edge revision {first}" in started.stderr
        assert "Invalid target: --bad-flag" in started.stderr
        assert tree(copy) == committed_tree(world.upstream, first)
        shutil.rmtree(copy)
    else:
        (copy / "skills/tick/marker").write_text("edited")
    second = world.publish("second")
    assert "session: switch" in world.session(world.plugin, "tick", "--loop").stdout
    started = world.pipeline("tick", "--loop", "--bad-flag")
    assert "Invalid target: --bad-flag" in started.stderr
    assert world.version()["revision"] == second


# --- Rollback ---


def test_rollback_restores_the_earlier_revision_and_waits_for_an_explicit_update(world):
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    second = world.publish("second")
    assert world.pipeline("update").returncode == 0
    queue = world.first / ".claude/worktrees/pr-7/dispatch.json"
    queue.parent.mkdir(parents=True)
    queue.write_text('{"pr_number": 7}')
    config = world.config.read_bytes()
    (world.gh / "offline").touch()

    result = world.pipeline("channel", "rollback")
    assert result.returncode == 0, result.stderr
    assert world.version()["revision"] == first
    assert world.config.read_bytes() == config
    assert queue.read_text() == '{"pr_number": 7}'

    # A new loop must not undo the rollback on its own.
    (world.gh / "offline").unlink()
    calls = len(world.gh_calls())
    assert "paused" in world.pipeline("tick", "--loop", "--bad-flag").stderr
    assert len(world.gh_calls()) == calls and world.version()["revision"] == first
    assert world.pipeline("channel", "rollback").returncode == 1
    assert world.pipeline("update").returncode == 0
    assert world.version()["revision"] == second


def test_rollback_wins_over_an_automatic_update_that_already_started(world, monkeypatch):
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    second = world.publish("second")
    assert world.pipeline("update").returncode == 0
    channels = world.module(monkeypatch)
    lock, rolled_back = channels.Store.lock, []

    @contextlib.contextmanager
    def after_a_rollback(store):
        if not rolled_back:
            rolled_back.append(world.pipeline("channel", "rollback"))
        with lock(store):
            yield

    monkeypatch.setattr(channels.Store, "lock", after_a_rollback)
    channels.check_before_loop(channels.Store())
    assert rolled_back[0].returncode == 0, rolled_back[0].stderr
    edge = json.loads((world.store / "state.json").read_text())["channels"]["edge"]
    assert (edge["active"], edge["hold"]) == (first, True)
    # Only the operator's own command resumes updates.
    assert world.pipeline("update").returncode == 0
    assert world.version()["revision"] == second
    assert world.version()["updates"] == "before each loop"


def test_a_loop_starts_when_its_update_check_cannot_write(world):
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    world.publish("second")
    world.store.chmod(0o500)
    try:
        ran = world.pipeline("tick", "--loop", "--bad-flag")
    finally:
        world.store.chmod(0o700)
    assert "edge update check failed" in ran.stderr and first in ran.stderr
    assert "Invalid target: --bad-flag" in ran.stderr
    assert world.version()["revision"] == first


def test_rollback_refuses_a_changed_copy_and_keeps_the_active_revision(world):
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    second = world.publish("second")
    assert world.pipeline("update").returncode == 0
    (world.store / "revisions" / first / "skills/tick/marker").write_text("edited")
    result = world.pipeline("channel", "rollback")
    assert result.returncode == 1 and first in result.stderr and "changed" in result.stderr
    assert world.version()["revision"] == second


# --- Sessions, helpers and new commands ---


def test_session_check_redirects_older_skill_text_and_the_tick_refuses_it(world):
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    old = world.store / "revisions" / first
    assert "session: current" in world.session(old, "tick").stdout
    second = world.publish("second")
    assert world.pipeline("update").returncode == 0
    new = world.store / "revisions" / second

    # Both stale shapes: an older edge revision, and the host's own plugin copy.
    for stale in (old, world.plugin):
        result = world.session(stale, "tick")
        assert result.returncode == 0, result.stderr
        assert "session: switch" in result.stdout
        assert f"root: {new}\n" in result.stdout
        assert f"skill: {new}/skills/tick/SKILL.md\n" in result.stdout
        for args in ([], ["--loop"]):
            refused = world.run(["bash", stale / "skills/tick/tick.sh", *args])
            assert refused.returncode == 3, refused
            assert second in refused.stderr and str(new) in refused.stderr
    # The refusal precedes the tick lock, every GitHub read and every worktree.
    state = world.first / ".claude/worktrees"
    assert {path.name for path in state.iterdir()} == {".tick-log"}
    logged = actions(world.first)
    assert logged.count("startup_revision_stale") == 4
    assert "startup_probe" not in logged
    events = world.pipeline("events", "--json").stdout
    assert events.count("startup_failure") == 4

    # An explicit pin is the operator's own choice, so it is not stale.
    pinned = world.run(["bash", old / "skills/tick/tick.sh"], env={"PR_PIPELINE_HOME": str(old)})
    assert "startup_revision_stale" not in pinned.stderr and second not in pinned.stderr


@pytest.mark.parametrize("override", ["another install", "relative", "missing", ""])
def test_an_override_exempts_only_the_install_that_it_names(world, override):
    assert world.pipeline("channel", "use", "edge", "--repo", "example/first").returncode == 0
    active_root = world.version()["root"]
    value = {"another install": active_root, "relative": "skills", "missing": "/missing"}.get(override, "")
    direct = ["bash", world.plugin / "skills/tick/tick.sh"]
    for args in ([], ["--loop"]):
        refused = world.run([*direct, *args], env={"PR_PIPELINE_HOME": value})
        assert refused.returncode == 3, refused
        assert "PR_PIPELINE_HOME" in refused.stderr
        assert "startup_revision_stale" in actions(world.first)
        assert "startup_probe" not in actions(world.first)
    if override != "another install":
        assert world.session(world.plugin, "tick", env={"PR_PIPELINE_HOME": value}).returncode == 3

    # The override pins the install that it names, also through a link.
    link = world.root / "linked plugin"
    link.symlink_to(world.plugin)
    for pin in (world.plugin, link):
        world.run(direct, env={"PR_PIPELINE_HOME": str(pin)})
        assert actions(world.first)[-2:] != ["startup_revision_stale", "tick_complete"]
    # A target without a channel keeps the behavior it had before channels.
    second = world.target("second")
    world.run(direct, cwd=second, env={"PR_PIPELINE_HOME": value})
    assert "startup_revision_stale" not in actions(second)


@pytest.mark.parametrize("args", [[], ["--loop"], ["#7"]])
def test_an_unusable_target_stops_with_the_startup_evidence(world, args):
    """A per-repository channel makes the tick resolve its target before the lock."""
    assert world.pipeline("channel", "use", "edge", "--repo", "example/other").returncode == 0
    bare = world.root / "no remote"
    git(world.root, "init", "-q", str(bare))
    result = world.run(["bash", world.plugin / "skills/tick/tick.sh", *args], cwd=bare)
    assert result.returncode == 3, result
    assert "target resolution failed" in result.stderr and "Traceback" not in result.stderr
    assert "tick-state: status=FAILED" in result.stderr
    assert actions(bare) == ["tick_scope_requested", "startup_target_invalid", "tick_complete"]


def test_direct_loop_start_checks_for_updates_before_it_runs(world):
    first = world.head()
    assert world.pipeline("channel", "use", "edge").returncode == 0
    second = world.publish("second")
    root = world.store / "revisions" / first
    # A one-shot tick does not check, so the active revision still matches.
    assert second not in world.run(["bash", root / "skills/tick/tick.sh"]).stderr
    assert world.version()["revision"] == first
    refused = world.run(["bash", root / "skills/tick/tick.sh", "--loop"])
    assert refused.returncode == 3 and second in refused.stderr
    assert world.version()["revision"] == second
    assert "session: switch" in world.session(root, "tick", "--loop").stdout


def test_session_reports_an_override_that_disagrees_with_the_loaded_text(world):
    result = world.session(world.plugin, "status", env={"PR_PIPELINE_HOME": str(ROOT)})
    assert "session: switch" in result.stdout and f"root: {ROOT}\n" in result.stdout


def test_setup_follows_the_repository_that_it_configures(world):
    """Setup can name any repository, so the working directory decides nothing."""
    assert world.pipeline("channel", "use", "edge").returncode == 0
    assert world.pipeline("channel", "use", "stable", "--repo", "example/second").returncode == 0
    second = world.target("second")
    edge, stable = world.version()["root"], world.version(cwd=second)["root"]
    for cwd in (world.first, second):
        shared = world.session(world.plugin, "setup", cwd=cwd).stdout
        assert "session: switch" in shared and f"root: {edge}\n" in shared
        assert "has no session check" not in shared
        named = world.session(world.plugin, "setup", "--repo", "Example/Second", cwd=cwd).stdout
        assert "session: delegate" in named and f"root: {stable}\n" in named
        assert f"skill: {stable}/skills/setup/SKILL.md\n" in named
        inherited = world.session(Path(edge), "setup", "--repo", "example/first", cwd=cwd).stdout
        assert "session: current" in inherited and f"root: {edge}\n" in inherited
        pinned = world.session(world.plugin, "setup", "--repo", "example/second", cwd=cwd,
                               env={"PR_PIPELINE_HOME": str(ROOT)}).stdout
        assert f"root: {ROOT}\n" in pinned
    assert world.session(world.plugin, "setup", "--repo", "../second").returncode != 0


def test_a_release_without_channels_cannot_take_over_the_launcher(world):
    """Run that release's own installer, as its setup text tells a session to."""
    assert world.pipeline("channel", "use", "edge").returncode == 0
    assert world.pipeline("channel", "use", "stable").returncode == 0
    shared = world.session(world.plugin, "setup")
    assert "session: current" in shared.stdout and f"root: {world.plugin}\n" in shared.stdout
    named = world.session(world.plugin, "setup", "--repo", "example/first").stdout
    release = Path(re.search(r"^root: (.*)$", named, re.M)[1])
    assert "session: delegate" in named and not (release / "skills/tick/lib/channels.py").exists()
    # Codex repeated the check from that root, where the command does not exist.
    assert "has no session check" in named
    status = world.session(world.plugin, "status").stdout
    assert "has no session check" in status
    assert Path(re.search(r"^skill: (.*)$", status, re.M)[1]).resolve() == release / "skills/status/SKILL.md"

    launcher = world.launcher.read_bytes()
    for check in ("setup", "status", "tick"):
        subprocess.run(["bash", release / "skills/tick/install-launcher.sh"], env=world.env, check=True,
                       capture_output=True)
        assert world.pipeline("version").returncode == 2, "this is the release's own launcher"
        # The next session check of any skill puts the channel launcher back.
        result = world.session(world.plugin, check)
        assert result.returncode == 0 and "launcher" in result.stderr
        assert world.launcher.read_bytes() == launcher
    assert world.pipeline("channel", "use", "edge").returncode == 0


@pytest.mark.parametrize("change", ["other channel", "unset", "copy changed", "malformed", "unnamed target"])
@pytest.mark.parametrize("args", [["--loop"], ["--only", "#5"]])
def test_a_release_without_the_stale_check_starts_only_while_it_is_selected(world, args, change):
    """Release 0.4.0 tells a session to run its tick.sh, long after the session check."""
    assert world.pipeline("channel", "use", "edge").returncode == 0
    assert world.pipeline("channel", "use", "stable", "--repo", "example/first").returncode == 0
    release = Path(world.version()["root"])
    shown = world.session(world.plugin, "tick").stdout
    root = Path(re.search(r"^root: (.*)$", shown, re.M)[1])
    skill = Path(re.search(r"^skill: (.*)$", shown, re.M)[1])
    assert "session: switch" in shown and skill == root / "skills/tick/SKILL.md"
    assert skill.read_bytes() == (release / "skills/tick/SKILL.md").read_bytes()
    printed = ["bash", root / "skills/tick/tick.sh"]
    # While the release is selected, its own tick and helpers run unchanged.
    world.started_by_release(release)
    started = world.run([*printed, *args])
    repeated = world.run([*printed, *args], env={"PR_PIPELINE_HOME": str(root)})
    for result in (started, repeated):
        assert result.returncode == 0 and result.stdout == " ".join(args) + "\n", result
    assert json.loads(world.run([*printed, "loop-status"]).stdout)["state"] == "unavailable"

    if change == "other channel":
        assert world.pipeline("channel", "unset", "--repo", "example/first").returncode == 0
    if change == "unset":
        world.config.write_text(CONFIG)
    if change == "copy changed":
        (release / "skills/tick/marker").write_text("edited")
    if change == "malformed":
        world.config.write_text(CONFIG + '\n[channel]\ndefault = "nightly"\n')
    if change == "unnamed target":
        git(world.first, "remote", "add", "fork", "https://github.com/example/fork.git")
    refused = world.run([*printed, *args])
    assert refused.returncode == 3 and not refused.stdout, refused
    assert {"other channel": world.head(), "unset": "no channel is selected", "copy changed": "changed on disk",
            "malformed": "nightly", "unnamed target": "PIPELINE_REPO"}[change] in refused.stderr
    # Claude Code put the printed root in the variable too. That is not the operator's pin.
    repeated = world.run([*printed, *args], env={"PR_PIPELINE_HOME": str(root)})
    assert (repeated.returncode, repeated.stdout, repeated.stderr) == (3, "", refused.stderr)
    # The release's own path is one, so it still starts.
    pinned = world.run([*printed, *args], env={"PR_PIPELINE_HOME": str(release)})
    assert pinned.returncode == 0, pinned
    other = world.run([*printed, *args], env={"PR_PIPELINE_HOME": str(world.plugin)})
    assert other.returncode == 3 and "PR_PIPELINE_HOME" in other.stderr


def test_every_answer_that_names_an_older_release_gives_the_checked_root(world):
    assert world.pipeline("channel", "use", "edge").returncode == 0
    edge = Path(world.version()["root"])
    assert world.pipeline("channel", "use", "stable").returncode == 0
    release = Path(world.version()["root"])
    # Preparing it needed the store once. A sandboxed session can only read.
    world.store.chmod(0o500)
    try:
        shown = world.session(world.plugin, "tick")
    finally:
        world.store.chmod(0o700)
    assert shown.returncode == 0, shown.stderr
    root = re.search(r"^root: (.*)$", shown.stdout, re.M)[1]
    assert root != str(release)
    refused = world.run(["bash", edge / "skills/tick/tick.sh"])
    assert refused.returncode == 3 and f"{root}/skills/tick/SKILL.md" in refused.stderr
    assert str(release / "skills") not in refused.stderr

    # An edited start script is not trusted. The next session check replaces it.
    start = Path(root) / "skills/tick/tick.sh"
    written = start.read_bytes()
    start.write_text("echo LOCAL_EDIT\n")
    assert f"root: {root}\n" in world.session(world.plugin, "tick").stdout
    assert start.read_bytes() == written
    assert tree(release) == committed_tree(world.upstream, release.name)

    # Without a channel, an older plugin is handed over the same way.
    plugin = world.legacy(world.root / "older plugin")
    world.list_plugin(plugin, VERSION)
    assert world.pipeline("channel", "unset").returncode == 0
    shown = world.session(edge, "tick").stdout
    handed = re.search(r"^root: (.*)$", shown, re.M)[1]
    assert handed not in (root, str(plugin))
    world.started_by_release(plugin)
    printed = ["bash", f"{handed}/skills/tick/tick.sh", "pr:7"]
    assert world.run(printed).stdout == "pr:7\n"
    assert world.pipeline("channel", "use", "edge").returncode == 0
    assert world.run(printed).returncode == 3
    # A session that keeps the older root in the variable still gets the new answer.
    again = world.session(world.plugin, "tick", env={"PR_PIPELINE_HOME": handed}).stdout
    assert f"root: {edge}\n" in again and "channel: edge" in again
    # The operator's own checkout is a pin, so its real path is the answer.
    pinned = world.session(world.plugin, "tick", env={"PR_PIPELINE_HOME": str(plugin)}).stdout
    assert f"root: {plugin}\n" in pinned


def test_a_session_does_not_install_a_launcher_that_never_had_channels(world):
    for path in world.launcher.parent.iterdir():
        path.unlink()
    subprocess.run(["bash", world.legacy("release") / "skills/tick/install-launcher.sh"],
                   env=world.env, check=True, capture_output=True)
    before = world.launcher.read_bytes()
    assert world.session(world.plugin, "status").returncode == 0
    assert [path.read_bytes() for path in world.launcher.parent.iterdir()] == [before]


def test_copied_launcher_reaches_a_command_that_only_the_selected_revision_has(world):
    assert world.pipeline("hello").returncode == 2
    assert world.pipeline("channel", "use", "edge").returncode == 0
    launcher = world.upstream / "skills/tick/pr-pipeline.sh"
    launcher.write_text(launcher.read_text().replace(
        'case "${1:-}" in\n', 'case "${1:-}" in\n  hello) echo "hello $2"; exit 0 ;;\n', 1))
    world.publish("second")
    assert world.pipeline("update").returncode == 0
    assert world.pipeline("hello", "a b").stdout == "hello a b\n"
    assert world.pipeline("typo").returncode == 2


@pytest.mark.parametrize("started_from", ["stable", "plugin", "replaced plugin", "Codex plugin"])
def test_helpers_stay_with_a_loop_from_before_channels(world, started_from):
    """Release 0.4.0 writes a loop record that does not name its revision."""
    if started_from == "stable":
        assert world.pipeline("channel", "use", "stable").returncode == 0
        install = Path(world.version()["root"])
    elif started_from == "Codex plugin":
        install = world.legacy(world.home / ".codex/plugins/cache/pr-pipeline/pr-pipeline" / VERSION)
        listed = {"installed": [{"pluginId": "pr-pipeline@pr-pipeline", "enabled": True, "version": VERSION}]}
        executable(world.bin / "codex", f"#!/bin/bash\necho '{json.dumps(listed)}'\n")
    else:
        install = world.legacy(world.root / "cache" / VERSION)
        current = world.root / "cache/99.0.0" if started_from == "replaced plugin" else install
        if current != install:
            shutil.copytree(world.plugin, current)
        world.list_plugin(current, current.name)

    with legacy_loop(world, install):
        assert world.pipeline("channel", "use", "edge").returncode == 0
        assert world.pipeline("status").stdout.splitlines()[-1] == str(install)
        shown = world.version()
        assert (shown["channel"], shown["loop_root"]) == ("edge", str(install))
        assert (session_root(world, "status") / "skills/status/SKILL.md").resolve() == install / "skills/status/SKILL.md"
        observed = json.loads(world.pipeline("tick", "loop-status").stdout)
        assert observed["state"] == "running" and "revision" not in observed["record"]
        # Another checkout has no loop, and a new tick follows the selection.
        assert world.version(cwd=world.target("second"))["loop_root"] is None
        assert "session: switch" in world.session(world.plugin, "tick").stdout
    assert world.version()["loop_root"] is None
    assert "REVISION: edge" in world.pipeline("status").stdout


@pytest.mark.parametrize("problem", ["missing", "changed", "never activated", "malformed table"])
def test_helpers_reach_the_live_loop_when_the_next_selection_cannot_run(world, problem):
    assert world.pipeline("channel", "use", "stable").returncode == 0
    install = Path(world.version()["root"])
    with legacy_loop(world, install):
        assert world.pipeline("channel", "use", "edge").returncode == 0
        (world.gh / "offline").touch()  # Nothing can repair the selection now.
        copy, state = Path(world.version()["root"]), world.store / "state.json"
        if problem == "missing":
            copy.rename(world.root / "moved")
        if problem == "changed":
            (copy / "skills/tick/marker").write_text("edited")
        if problem == "never activated":
            held = json.loads(state.read_text())
            del held["channels"]["edge"]
            state.write_text(json.dumps(held))
        if problem == "malformed table":
            world.config.write_text(world.config.read_text().replace('"edge"', '"nightly"'))
        assert world.pipeline("status").stdout.splitlines()[-1] == str(install)
        assert json.loads(world.pipeline("tick", "loop-status").stdout)["state"] == "running"
        assert (session_root(world, "status") / "skills/status/SKILL.md").resolve() == install / "skills/status/SKILL.md"
        # New work and another checkout still need the selection.
        assert world.pipeline("tick", "--loop").returncode == 3
        assert world.session(world.plugin, "tick").returncode == 3
        assert world.pipeline("status", cwd=world.target("second")).returncode == 3
    assert world.pipeline("status").returncode == 3


@pytest.mark.parametrize("host,state", [
    ("Claude Code", "missing"), ("Claude Code", "{"), ("Claude Code", "[]"), ("Claude Code", "directory"),
    ("replaced", "{"), ("Codex", "missing")])
def test_helpers_reach_a_host_plugin_loop_without_channel_state(world, host, state):
    """The host's own inventory lists that install, so the state file proves nothing about it."""
    if host == "Codex":
        install = world.legacy(world.home / ".codex/plugins/cache/pr-pipeline/pr-pipeline" / VERSION)
        listed = {"installed": [{"pluginId": "pr-pipeline@pr-pipeline", "enabled": True, "version": VERSION}]}
        executable(world.bin / "codex", f"#!/bin/bash\necho '{json.dumps(listed)}'\n")
    else:
        install = world.legacy(world.root / "cache" / VERSION)
        world.list_plugin(install, VERSION)
        if host == "replaced":
            shutil.copytree(world.plugin, world.root / "cache/99.0.0")
            world.list_plugin(world.root / "cache/99.0.0", "99.0.0")
    path = world.store / "state.json"
    with legacy_loop(world, install):
        assert world.pipeline("channel", "use", "edge").returncode == 0
        path.rename(world.root / "held")
        if state == "directory":
            path.mkdir()
        elif state != "missing":
            path.write_text(state)
        assert world.pipeline("status").stdout.splitlines()[-1] == str(install)
        assert json.loads(world.pipeline("tick", "loop-status").stdout)["state"] == "running"
        assert (session_root(world, "status") / "skills/status/SKILL.md").resolve() == install / "skills/status/SKILL.md"
        # Nothing else may use the unusable selection.
        for args in (("tick",), ("tick", "--loop"), ("labels", "vocabulary"), ("version",)):
            assert world.pipeline(*args).returncode == 3, args
        assert world.session(world.plugin, "tick").returncode == 3
        assert world.pipeline("status", cwd=world.target("second")).returncode == 3
    assert world.pipeline("status").returncode == 3
    path.rmdir() if state == "directory" else path.unlink(missing_ok=True)
    (world.root / "held").rename(path)
    assert "REVISION: edge" in world.pipeline("status").stdout


@pytest.mark.parametrize("state", ["missing", "{"])
def test_a_stored_loop_still_needs_the_state_that_lists_it(world, state):
    assert world.pipeline("channel", "use", "stable").returncode == 0
    install = Path(world.version()["root"])
    path = world.store / "state.json"
    with legacy_loop(world, install):
        held = path.read_bytes()
        path.unlink() if state == "missing" else path.write_text(state)
        refused = world.pipeline("status")
        assert refused.returncode == 3 and not refused.stdout, refused
        path.write_bytes(held)
        assert world.pipeline("status").stdout.splitlines()[-1] == str(install)


def test_helpers_do_not_run_a_changed_copy_of_the_live_loop(world):
    assert world.pipeline("channel", "use", "stable").returncode == 0
    install = Path(world.version()["root"])
    with legacy_loop(world, install):
        status = install / "skills/status/status.sh"
        original = status.read_bytes()
        status.write_text("echo LOCAL_EDIT\n")
        refused = world.pipeline("status")
        assert refused.returncode == 3 and "changed on disk" in refused.stderr
        # Enrollment requires an intact offline return. Test a later edit
        # separately while this same release loop is still alive.
        assert world.pipeline("channel", "use", "edge").returncode == 1
        status.write_bytes(original)
        assert world.pipeline("channel", "use", "edge").returncode == 0
        status.write_text("echo LOCAL_EDIT\n")
        shown = world.pipeline("status")
        assert "REVISION: edge" in shown.stdout and "LOCAL_EDIT" not in shown.stdout
        assert install.name in shown.stderr and "PR_PIPELINE_HOME" in shown.stderr
    assert "running loop" not in world.pipeline("status").stderr


def test_a_loop_record_cannot_name_an_install_that_no_host_lists(world):
    """The record is target state. Its process must run an install the operator has."""
    assert world.pipeline("channel", "use", "edge").returncode == 0
    planted = world.legacy(world.first / "planted")
    with legacy_loop(world, planted):
        result = world.pipeline("status")
        assert "REVISION: edge" in result.stdout and str(planted) not in result.stdout
        assert "PR_PIPELINE_HOME" in result.stderr, "the operator learns that the loop differs"
        assert world.version()["loop_root"] is None
    record = world.first / ".claude/worktrees/.tick-state/loop.json"
    with legacy_loop(world, Path(world.version()["root"]).parent / world.commit(f"v{VERSION}")):
        # The process is real, but the record must identify that same process.
        record.write_text(json.dumps({**json.loads(record.read_text()), "process_start_time": 1.0}))
        assert world.version()["loop_root"] is None
        for pid in (0, -1, True, "1", None, 2**40):
            record.write_text(json.dumps({**json.loads(record.read_text()), "pid": pid}))
            assert world.version()["loop_root"] is None


def test_opt_in_warns_about_an_override_and_an_older_host_plugin(world):
    (world.plugin / "skills/tick/lib/channels.py").unlink()
    result = world.pipeline("channel", "use", "edge", env={"PR_PIPELINE_HOME": str(ROOT)})
    assert result.returncode == 0, result.stderr
    assert "PR_PIPELINE_HOME" in result.stderr
    # The version can be the same, and then an update keeps the old files.
    assert "claude plugin uninstall pr-pipeline@pr-pipeline" in result.stderr
    assert "claude plugin install pr-pipeline@pr-pipeline" in result.stderr
    assert "plugin update" not in result.stderr


def test_the_guide_gives_the_steps_that_the_warning_gives(world, monkeypatch):
    guide = (SKILL / "README.md").read_text().split("### Select a channel")[1].split("###")[0]
    steps = world.module(monkeypatch).HOST_INSTALL
    assert set(steps) == {"Claude Code", "Codex"}
    for command in sum(steps.values(), ()):
        assert command in guide, command


@pytest.mark.parametrize("args", [["--only", "#5"], ["--loop", "--only", "#5"]])
def test_terminal_rechecks_a_legacy_tick_at_handover(world, args):
    assert world.pipeline("channel", "use", "stable").returncode == 0
    release = Path(world.version()["root"])
    world.started_by_release(release)
    assert world.pipeline("tick", *args).stdout == " ".join(args) + "\n"
    # Change channels after resolution, before the selected launcher executes.
    executable(world.bin / "bash", f"""#!/bin/bash
if [[ $1 == */skills/tick/pr-pipeline.sh && $2 == tick ]]; then
  selected="$PR_PIPELINE_HOME"
  unset PR_PIPELINE_HOME PR_PIPELINE_SELECTED
  "{world.launcher}" channel use edge >&2 || exit 99
  export PR_PIPELINE_HOME="$selected" PR_PIPELINE_SELECTED="$selected"
fi
exec /bin/bash "$@"
""")
    refused = world.pipeline("tick", *args)
    assert world.version()["channel"] == "edge"
    assert refused.returncode == 3 and not refused.stdout and world.head() in refused.stderr, refused
    assert not (world.first / ".claude").exists()
    assert world.pipeline("tick", *args, env={"PR_PIPELINE_HOME": str(release)}).returncode == 0


def test_unknown_loop_identity_does_not_redirect_helpers(world):
    assert world.pipeline("channel", "use", "edge").returncode == 0
    assert world.pipeline("channel", "use", "stable").returncode == 0
    record = world.first / ".claude/worktrees/.tick-state/loop.json"
    with legacy_loop(world, Path(world.version()["root"])):
        record.write_text(json.dumps({**json.loads(record.read_text()), "host": "other-host",
                                      "revision": world.head()}))
        status = json.loads(world.pipeline("tick", "loop-status").stdout)
        assert (status["state"], status["reason"]) == ("unknown", "host_mismatch")
        assert world.version()["loop_revision"] is None
        assert "channel: stable" in world.session(world.plugin, "status").stdout


def test_replaced_loop_record_restarts_helper_selection(world, monkeypatch):
    assert world.pipeline("channel", "use", "edge").returncode == 0
    edge = Path(world.version()["root"])
    assert world.pipeline("channel", "use", "stable").returncode == 0
    older = Path(world.version()["root"])
    module = world.module(monkeypatch)
    monkeypatch.chdir(world.first)
    run = module._run
    path = world.first / ".claude/worktrees/.tick-state/loop.json"
    with legacy_loop(world, older):
        first = json.loads(path.read_text())
        calls = []

        def replace_before_classifier(argv, **kwargs):
            if "loop-status" in argv:
                if not calls:
                    # Model a successor with a verified process, preserving the
                    # live PID to prove that even that match is insufficient.
                    path.write_text(json.dumps({**first, "invocation_id": "new", "revision": edge.name}))
                calls.append(argv[1])
            return run(argv, **kwargs)

        monkeypatch.setattr(module, "_run", replace_before_classifier)
        choice = module.choose_for_command(module.Store(), "enqueue", ["#7"])
        assert choice.root == edge
        assert calls == [root / module.TICK_CODE for root in (older, edge)]


@pytest.mark.parametrize("damage", ["partial", "unrelated", "blank", "extra", "duplicate", "missing policy"])
def test_offline_edge_use_needs_the_committed_check_set(world, damage):
    assert world.pipeline("channel", "use", "edge").returncode == 0
    path = world.store / "state.json"
    state = json.loads(path.read_text())
    (world.gh / "offline").touch()
    edge = state["channels"]["edge"]
    if damage == "missing policy":
        release = state["channels"]["stable"]["active"]
        state["revisions"][release]["evidence"]["edge"] = state["revisions"][edge["active"]]["evidence"]["edge"]
        edge["earlier"] = [release]
        commands = [("channel", "rollback")]
    else:
        evidence = state["revisions"][edge["active"]]["evidence"]["edge"]
        names = evidence["checks"]
        evidence["checks"] = {"partial": ["shellcheck"], "unrelated": ["unrelated"], "blank": [" "],
                              "extra": names + ["another"], "duplicate": names + names[:1]}[damage]
        commands = [("version",), ("status",), ("tick", "loop-status")]
    path.write_text(json.dumps(state))
    before = path.read_bytes()
    for args in commands:
        result = world.pipeline(*args)
        assert result.returncode in (1, 3) and not result.stdout, result
    if damage != "missing policy":
        assert world.session(world.plugin, "tick").returncode == 3
    assert path.read_bytes() == before


@pytest.mark.parametrize("damage", ["missing", "file", "other link", "directory link", "generated link"])
def test_checked_view_repairs_every_link_before_delegation(world, damage):
    assert world.pipeline("channel", "use", "stable").returncode == 0
    release = Path(world.version()["root"])
    view = session_root(world, "tick")
    name = {"directory link": "skills/setup", "generated link": "skills/tick/tick.sh"}.get(
        damage, "skills/tick/SKILL.md")
    link = view / name
    original = link.read_bytes() if damage == "generated link" else None
    for action in ("session", "update"):
        link.unlink(missing_ok=True)
        if damage == "file":
            link.write_text("different instructions")
        elif damage == "generated link":
            extra = world.root / "other"
            extra.write_bytes(original)
            link.symlink_to(extra)
        elif damage != "missing":
            link.symlink_to(world.plugin / name)
        if action == "session":
            view.parent.chmod(0o500)
            try:
                refused = world.session(world.plugin, "tick")
                assert refused.returncode == 3 and not refused.stdout
                assert "pr-pipeline update stable" in refused.stderr
            finally:
                view.parent.chmod(0o700)
            assert session_root(world, "tick") == view
        else:
            assert world.pipeline("update").returncode == 0
        if original:
            assert not link.is_symlink() and link.read_bytes() == original
        else:
            assert link.is_symlink() and link.readlink() == release / name
    assert tree(release) == committed_tree(world.upstream, release.name)


@pytest.mark.parametrize("damage", ["missing", "edited", "lost state"])
def test_edge_enrollment_and_recovery_keep_stable_ready_offline(world, damage):
    release = world.commit(f"v{VERSION}")
    assert world.pipeline("update", "stable").returncode == 0
    root = world.store / "revisions" / release
    second = world.target("second")
    if damage == "lost state":
        assert world.pipeline("channel", "use", "edge").returncode == 0
        assert world.pipeline("channel", "use", "stable", "--repo", "example/second").returncode == 0
        (world.store / "state.json").rename(world.root / "previous")
        assert world.pipeline("update").returncode == 0
        assert world.version(cwd=second)["revision"] == release
    else:
        if damage == "edited":
            config = world.config.read_bytes()
            (root / "skills/status/SKILL.md").write_text("edited")
            refused = world.pipeline("channel", "use", "edge")
            assert refused.returncode == 1 and "changed on disk" in refused.stderr, refused
            assert world.config.read_bytes() == config
        shutil.rmtree(root)
        assert world.pipeline("channel", "use", "edge").returncode == 0
    (world.gh / "offline").touch()
    assert world.pipeline("channel", "use", "stable").returncode == 0
    assert world.version()["revision"] == release


def test_legacy_dashboard_reports_its_revision_and_the_next_loop(world):
    assert world.pipeline("channel", "use", "stable").returncode == 0
    release = Path(world.version()["root"])
    for running in (False, True):
        with legacy_loop(world, release) if running else contextlib.nullcontext():
            if running:
                assert world.pipeline("channel", "use", "edge").returncode == 0
            dashboard = session_root(world, "status") / "skills/status/status.sh"
            for shown in (world.pipeline("status"), world.run(["bash", dashboard])):
                assert shown.returncode == 0 and shown.stdout.splitlines()[-1] == str(release)
                assert f"REVISION: stable · version {VERSION} · revision {release.name}" in shown.stdout
                assert (f"new loops use edge {world.head()}" in shown.stdout) == running


@pytest.mark.parametrize("channel", ["stable", "edge"])
def test_dashboard_honors_an_explicit_stored_pin(world, channel):
    assert world.pipeline("channel", "use", channel).returncode == 0
    root = Path(world.version()["root"])
    pin = {"PR_PIPELINE_HOME": str(root)}
    for other in (channel, "edge" if channel == "stable" else "stable"):
        assert world.pipeline("channel", "use", other).returncode == 0
        assert world.version(env=pin)["channel"] == "override"
        dashboard = session_root(world, "status", pin) / "skills/status/status.sh"
        for shown in (world.pipeline("status", env=pin), world.run(["bash", dashboard], env=pin)):
            assert f"REVISION: override · version {VERSION} · revision {root.name}" in shown.stdout
            assert "new loops use" not in shown.stdout


def test_pre_channel_plugin_with_portable_manifest_remains_a_valid_fallback(world):
    # Main added the second manifest before channels, still at version 0.4.0.
    plugin = world.legacy("pre-channel")
    shutil.copy(world.plugin / "plugin.json", plugin)
    world.list_plugin(plugin, VERSION)
    assert world.pipeline("channel", "use", "edge").returncode == 0
    removed = world.pipeline("channel", "unset")
    assert removed.returncode == 0, removed.stderr
    assert world.pipeline("tick", "loop-status").returncode == 0


def test_a_delegated_legacy_dashboard_refuses_a_later_edit(world):
    assert world.pipeline("channel", "use", "stable").returncode == 0
    release = Path(world.version()["root"])
    dashboard = session_root(world, "status") / "skills/status/status.sh"
    script = release / "skills/status/status.sh"
    script.write_text("echo LOCAL_EDIT\n")
    refused = world.run(["bash", dashboard])
    assert refused.returncode == 3 and "changed on disk" in refused.stderr
    assert "LOCAL_EDIT" not in refused.stdout
    pinned = world.pipeline("status", env={"PR_PIPELINE_HOME": str(release)})
    assert "LOCAL_EDIT" in pinned.stdout and "REVISION: override" in pinned.stdout


def test_legacy_fallback_rechecks_selection_after_plugin_discovery(world):
    assert world.pipeline("update", "stable").returncode == 0
    plugin = world.legacy("pre-channel")
    world.list_plugin(plugin, VERSION)
    world.started_by_release(plugin)
    assert world.pipeline("tick", "#5").stdout == "#5\n"
    inventory = world.bin / "claude"
    executable(inventory, f"""#!/bin/bash
if [[ ! -e "{world.root}/switched" ]]; then
  touch "{world.root}/switched"
  "{world.launcher}" channel use edge >&2 || exit 99
fi
cat "{world.root}/plugins.json"
""")
    refused = world.pipeline("tick", "#5")
    assert world.version()["channel"] == "edge"
    assert refused.returncode == 3 and not refused.stdout and world.head() in refused.stderr


def test_rollback_rejects_an_incomplete_install_with_a_matching_digest(world, monkeypatch):
    assert world.pipeline("channel", "use", "edge").returncode == 0
    earlier = Path(world.version()["root"])
    current = world.publish("complete")
    assert world.pipeline("update").returncode == 0
    # Model the state an earlier launcher accepted from a partial commit.
    (earlier / "skills/tick/lib/prompts/pr-body-contract.md").unlink()
    path = world.store / "state.json"
    state = json.loads(path.read_bytes())
    state["revisions"][earlier.name]["digest"] = world.module(monkeypatch).tree_digest(earlier)
    path.write_text(json.dumps(state))
    result = world.pipeline("channel", "rollback")
    assert result.returncode == 1 and "pr-body-contract.md" in result.stderr
    assert world.version()["revision"] == current and json.loads(path.read_bytes()) == state


# --- Helpers ---


class World:
    """One operator home, one upstream and any number of target checkouts."""

    def __init__(self, template: Path, tmp_path: Path) -> None:
        self.home = tmp_path / "operator home"
        self.gh = tmp_path / "gh"
        self.bin = tmp_path / "bin"
        self.upstream = tmp_path / "upstream"
        self.plugin = tmp_path / "plugin cache"
        self.root = tmp_path
        for path in (self.home, self.gh, self.bin):
            path.mkdir()
        subprocess.run(["git", "clone", "-q", template, self.upstream], check=True)
        git(self.upstream, "checkout", "-q", "-B", "main")
        shutil.copytree(template, self.plugin, ignore=shutil.ignore_patterns(".git"))
        self.config = self.home / ".claude/pr-pipeline/config.toml"
        self.store = self.config.parent / "channels"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(CONFIG)
        executable(self.bin / "gh", GH_SHIM)
        executable(self.bin / "codex", "#!/bin/sh\necho 'codex-cli 0.180.0'\n")
        self.list_plugin(self.plugin, VERSION)
        executable(self.bin / "claude", '#!/bin/bash\n[[ "$*" == "plugin list --json" ]] || exit 91\n'
                                        f'cat "{self.root}/plugins.json"\n')
        dropped = ("PR_PIPELINE_", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "PIPELINE_", "GIT_")
        self.env = {key: value for key, value in os.environ.items() if not key.startswith(dropped)}
        self.env.update(
            HOME=str(self.home), PATH=f"{self.bin}:{os.environ['PATH']}",
            PR_PIPELINE_PYTHON=sys.executable, GH_STATE=str(self.gh), GH_UPSTREAM=str(self.upstream),
            GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.{self.upstream.as_uri()}.insteadOf",
            GIT_CONFIG_VALUE_0=UPSTREAM_URL,
        )
        self.release(f"v{VERSION}")
        self.write_checks(self.head(), self.runs(self.head()))
        self.first = self.target("first")
        subprocess.run(["bash", self.plugin / "skills/tick/install-launcher.sh"],
                       env=self.env, check=True, capture_output=True)
        self.launcher = self.home / ".claude/pr-pipeline/bin/pr-pipeline"

    def target(self, name: str) -> Path:
        path = self.root / f"target {name}"
        if not path.exists():
            git(self.root, "init", "-q", str(path))
            git(path, "remote", "add", "origin", f"https://github.com/example/{name}.git")
        return path

    def run(self, argv, *, cwd=None, env=None):
        return subprocess.run(list(map(str, argv)), cwd=cwd or self.first, env={**self.env, **(env or {})},
                              capture_output=True, text=True, timeout=90)

    def pipeline(self, *args, cwd=None, env=None, check_env=None):
        return self.run([self.launcher, *args], cwd=cwd, env={**(env or {}), **(check_env or {})})

    def session(self, root: Path, *args, cwd=None, env=None):
        return self.run(["bash", root / "skills/tick/pr-pipeline.sh", "session", *args], cwd=cwd, env=env)

    def list_plugin(self, install: Path, version: str) -> None:
        (self.root / "plugins.json").write_text(json.dumps([{
            "id": "pr-pipeline@pr-pipeline", "enabled": True, "scope": "user", "version": version, "installPath": str(install)}]))

    def legacy(self, path) -> Path:
        """Install the release from before channels outside the channel store."""
        path = self.root / path
        git(self.root, "clone", "-q", "--branch", f"v{VERSION}", str(self.upstream), str(path))
        return path

    def started_by_release(self, install: Path) -> None:
        """Make the release's tick print its arguments, and accept that as its content."""
        code = install / "skills/tick/lib/tick.py"
        code.write_text(code.read_text().replace(
            '    assert sys.argv[1:] == ["--loop"], sys.argv\n', '    raise SystemExit(print(*sys.argv[1:]))\n'))
        path = self.store / "state.json"
        state = json.loads(path.read_text())
        if install.name in state["revisions"]:
            digest = self.run([sys.executable, "-B", "-c", "import sys, pathlib, channels; "
                               "print(channels.tree_digest(pathlib.Path(sys.argv[1])))", install],
                              env={"PYTHONPATH": str(SKILL / "lib")}).stdout.strip()
            state["revisions"][install.name]["digest"] = digest
            path.write_text(json.dumps(state))

    def module(self, monkeypatch):
        """Load the channel code in this process, with this operator's environment."""
        for name in set(os.environ) - set(self.env):
            monkeypatch.delenv(name)
        for name, value in self.env.items():
            monkeypatch.setenv(name, value)
        spec = importlib.util.spec_from_file_location("channels_under_test", SKILL / "lib/channels.py")
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        return module

    def version(self, *, cwd=None, env=None) -> dict:
        result = self.pipeline("version", "--json", cwd=cwd, env=env)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def commit(self, ref: str) -> str:
        return git(self.upstream, "rev-parse", f"{ref}^{{commit}}")

    def head(self) -> str:
        return self.commit("main")

    def publish(self, marker: str) -> str:
        """Merge one commit to the upstream main branch with every check green."""
        save(self.upstream, marker, "skills/tick/marker", marker)
        self.write_checks(self.head(), self.runs(self.head()))
        return self.head()

    def publish_release(self, version: str) -> str:
        for manifest in ("plugin.json", ".claude-plugin/plugin.json"):
            path = self.upstream / manifest
            path.write_text(path.read_text().replace(f'"{VERSION}"', f'"{version}"'))
        revision = self.publish(f"release {version}")
        git(self.upstream, "tag", f"v{version}")
        self.release(f"v{version}")
        return revision

    def release(self, tag: str) -> None:
        (self.gh / "release.json").write_text(
            json.dumps({"tag_name": tag, "draft": False, "prerelease": False}))

    def runs(self, sha: str) -> list[dict]:
        return [{"name": name, "status": "completed", "conclusion": "success", "head_sha": sha,
                 "app": {"slug": "github-actions"}}
                for name in json.loads((ROOT / POLICY).read_text())["checks"]]

    def write_checks(self, sha: str, runs: list[dict], total: int | None = None) -> None:
        page = {"total_count": len(runs) if total is None else total, "check_runs": runs}
        (self.gh / f"checks-{sha}.json").write_text(json.dumps([page]))

    def gh_calls(self) -> list:
        log = self.gh / "calls"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@contextlib.contextmanager
def legacy_loop(world: World, install: Path):
    """Run the published loop record code from ``install`` in the first target."""
    stop, record = world.first / "stop", world.first / ".claude/worktrees/.tick-state/loop.json"
    stop.unlink(missing_ok=True)
    proc = subprocess.Popen(["bash", install / "skills/tick/tick.sh", "--loop"], cwd=world.first, env=world.env)
    try:
        wait_until(lambda: record.exists() or proc.poll() is not None)
        assert proc.poll() is None
        yield proc
    finally:
        stop.touch()
        assert proc.wait(timeout=30) == 0
        record.unlink(missing_ok=True)


def session_root(world, skill, env=None) -> Path:
    result = world.session(world.plugin, skill, env=env)
    assert result.returncode == 0, result.stderr
    return Path(re.search(r"^root: (.*)$", result.stdout, re.M)[1])


def actions(target: Path) -> list[str]:
    """Every tick log action of a target, oldest first."""
    return [json.loads(line)["action"]
            for log in sorted((target / ".claude/worktrees/.tick-log").iterdir())
            for line in log.read_text().splitlines()]


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
        cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def save(repo: Path, message: str, path: str = "", content: str = "") -> None:
    if path:
        (repo / path).write_text(content)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def executable(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(0o755)


def tree(root: Path) -> dict[str, tuple[bool, bytes]]:
    """Every file with its content and executable bit, without interpreter caches."""
    return {str(path.relative_to(root)):
            (False, os.readlink(path).encode()) if path.is_symlink() else (os.access(path, os.X_OK), path.read_bytes())
            for path in root.rglob("*") if path.is_file() and "__pycache__" not in path.parts}


def committed_tree(repo: Path, revision: str) -> dict[str, tuple[bool, bytes]]:
    listed = {}
    for line in git(repo, "ls-tree", "-r", revision).splitlines():
        meta, name = line.split("\t")
        mode, _, blob = meta.split()
        content = subprocess.run(["git", "-C", repo, "cat-file", "blob", blob],
                                 check=True, capture_output=True).stdout
        listed[name] = (mode == "100755", content)
    return listed


def active(raw: bytes) -> dict:
    return {name: entry["active"] for name, entry in json.loads(raw)["channels"].items()}


def wait_until(condition, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.05)
