"""Offline process tests for the real tick.py --loop CLI.

Run from the source checkout with Python 3.13 and pytest installed.
    python3.13 -m pytest skills/tick/lib/test_smoke_loop.py -q
Use .venv/bin/python if pytest is installed in the project virtual environment.
See ../DEBUG.md for timing, diagnostics and the external service boundary.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import codex_write_wrapper
import discussion_context
import pipeline
import process_control
import pytest
import tick

from conftest import PICKUP_SHIM, seed_managed_pr


@pytest.fixture
def loop_repo(tmp_path):
    return make_loop_repo(tmp_path)


@pytest.fixture
def smoke_repo(tmp_path):
    """Keep adopted orphans waitable even on Linux hosts with a non-reaping PID 1."""
    repo, env = make_loop_repo(tmp_path, guarded=True)
    if sys.platform == "linux":
        import ctypes

        prctl = ctypes.CDLL(None).prctl
        previous = ctypes.c_int()
        assert prctl(37, ctypes.byref(previous), 0, 0, 0) == 0  # PR_GET_CHILD_SUBREAPER
        assert prctl(36, 1, 0, 0, 0) == 0  # PR_SET_CHILD_SUBREAPER
    try:
        yield repo, env
    finally:
        try:
            cleanup_engines(repo)
        finally:
            if sys.platform == "linux":
                assert prctl(36, previous.value, 0, 0, 0) == 0
    unexpected = repo / "unexpected"
    assert not unexpected.exists(), unexpected.read_text()


@pytest.fixture
def graphql_read(smoke_repo):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:changes-requested")

    def read(*args):
        result = run_gh_shim(repo, env, *args)
        result.check_returncode()
        return json.loads(result.stdout)

    return read


def test_loop_pins_codex_choices_while_holds_and_routes_stay_live(loop_repo, tmp_path):
    repo, env = loop_repo
    launcher = ["bash", str(Path(__file__).parents[1] / "tick.sh")]
    prefs = tmp_path / "home/config.toml"
    prefs.write_text('model="gpt-first"\nmodel_reasoning_effort="low"\n')
    env.update(LOOP_TEST_STAGE="implement", LOOP_TEST_ENGINE="codex", CODEX_HOME=str(prefs.parent))
    write_peer(tmp_path / "bin/codex", ENGINE_SHIM)
    config = Path(env["PR_PIPELINE_CONFIG"])
    with config.open("a") as out:
        out.write('impl_engine="codex"\n')
    (repo / "label").write_text("ai:available")
    items = {f"issue:{n}": dict(scope_item(n), title="Other", body="", closedByPullRequestsReferences=[])
             for n in (8, 9)}
    targets = repo / "target-items.json"
    targets.write_text(json.dumps(items))
    preview = subprocess.check_output([*launcher, "config", "--json"], cwd=repo, env=env)
    first = json.loads(preview)["config"]["routes"]["implement"]
    stderr = repo / "loop.stderr"
    with stderr.open("w") as err:
        proc = subprocess.Popen([*launcher, "--loop", "--only", "#7,#8,#9"], cwd=repo, env=env,
                                stdout=err, stderr=err, start_new_session=True)
        try:
            wait_for(lambda: cadence_lines(stderr) and (repo / "engine-started").exists(), proc, stderr, 90)
            prefs.write_text('model="gpt-second"\nmodel_reasoning_effort="high"\n')
            # While this loop is alive a separate checkout reads the new preferences.
            other_root = tmp_path / "other"
            other_root.mkdir()
            other, other_env = make_loop_repo(other_root)
            other_env.update(LOOP_TEST_STAGE="implement", LOOP_TEST_ENGINE="codex", CODEX_HOME=str(prefs.parent))
            write_peer(other_root / "bin/codex", ENGINE_SHIM)
            (other / "label").write_text("ai:available")
            (other / "engine-exit").touch()
            subprocess.run([*launcher, "#7", "--impl-engine", "codex"], cwd=other, env=other_env,
                           check=True, capture_output=True, timeout=90)
            for item in items.values():
                item["labels"] = [{"name": "ai:available"}]
            items["issue:9"]["labels"].append({"name": "ai:needs-human-decision"})
            targets.write_text(json.dumps(items))
            (repo / "engine-started").unlink()
            wake = repo / ".claude/worktrees/.tick-state/wake-request"
            wake.touch()
            wait_for(lambda: len(cadence_lines(stderr)) >= 2, proc, stderr, 90)
            entries = [json.loads(line) for line in tick_log_text(repo).splitlines() if line]
            launches = [e for e in entries if e["action"] == "launch"]
            assert [e["pr"] for e in launches] == [7, 8], stderr.read_text()
            assert any(e["pr"] == 9 and e["reason"] == "human hold label present" for e in entries)
            assert not (repo / ".claude/worktrees/issue-9").exists()
            wait_for(lambda: all((r / "engine-started").exists() for r in (repo, other)), proc, stderr, 30)
            for checkout, count, model, effort in ((repo, 2, "gpt-first", "low"), (other, 1, "gpt-second", "high")):
                calls = [json.loads(line) for line in (checkout / "calls.jsonl").read_text().splitlines()]
                engines = [call for call in calls if call[0] == "codex"]
                assert len(engines) == count
                for argv in engines:
                    assert argv[argv.index("--model") + 1] == model
                    assert f'model_reasoning_effort="{effort}"' in argv
            for event in launches:
                for key in ("model", "effort", "model_source", "effort_source"):
                    assert event["details"][key] == first[key]
            config.write_text(config.read_text().replace('impl_engine="codex"', 'impl_engine="claude"'))
            wake.touch()
            assert proc.wait(timeout=90) == 3, stderr.read_text()
            assert "engine changed" in stderr.read_text()
        finally:
            if proc.poll() is None:
                proc.terminate()
            (repo / "engine-exit").touch()
            proc.wait(timeout=15)


@pytest.mark.parametrize("stage", ["implement", "fix"])
@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_writer_leaves_publication_to_controller(smoke_repo, stage, engine):
    repo, env = smoke_repo
    env.update(LOOP_TEST_STAGE=stage, LOOP_TEST_ENGINE=engine)
    if engine == "codex":
        codex = Path(env["PATH"].split(os.pathsep)[0]) / "codex"
        write_peer(codex, ENGINE_SHIM, guarded=True)
    issue = stage == "implement"
    (repo / "label").write_text("ai:available" if issue else "ai:changes-requested")
    (repo / "engine-exit").touch()
    run = subprocess.run(
        ["bash", str(Path(__file__).parents[1] / "tick.sh"), "#7" if issue else "pr:7",
         "--impl-engine", engine], cwd=repo, env=env, capture_output=True, text=True, timeout=60,
    )
    assert run.returncode == 0, run.stderr
    work = repo / ".claude/worktrees" / ("issue-7" if issue else "pr-7")
    deadline = time.monotonic() + 15
    while not (work / "result.json").exists() or not (work / "result.json").stat().st_size:
        assert time.monotonic() < deadline, run.stderr
        time.sleep(0.05)
    marker = json.loads((work / "dispatch.json").read_text())
    prompt = (work / "prompt.txt").read_text()
    if issue:
        assert "Implementation head:" in prompt
    argv = json.loads((repo / "engine-route.json").read_text())["argv"]
    print(stage, marker["engine"], "push instruction", "git push " in prompt,
          "push grant", any("Bash(git push" in arg for arg in argv))
    assert "git push " not in prompt
    assert "Do not push" in prompt and "What:" in prompt and "Why:" in prompt
    assert marker["base_sha"] in prompt and marker["engine"] == engine
    assert not any("Bash(git push" in arg for arg in argv)
    launch, = launches(repo)
    assert launch["argv"] == [engine, *argv]
    assert marker["publication"]["remote"] == "origin"
    assert marker["publication"]["branch"] == ("agent/issue-7" if issue else "fix")


@pytest.mark.parametrize("stage, mode, legacy, explicit, override, cross_engine", [
    ("implement", "queue", False, False, True, False),
    ("implement", "target", True, False, True, False),
    ("implement", "target", False, False, False, False),
    ("fix", "target", False, False, True, False),
    ("fix", "loop", True, False, True, False),
    ("fix", "target", False, True, True, False),
    ("fix", "target", False, False, False, False),
    ("fix", "target", False, False, False, True),
])
def test_impl_settings_public_launcher_emits_inherited_or_explicit_route(
    smoke_repo, stage, mode, legacy, explicit, override, cross_engine,
):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = stage
    kind = "issue" if stage == "implement" else "pr"
    (repo / "label").write_text("ai:available" if stage == "implement" else "ai:changes-requested")
    config = Path(env["PR_PIPELINE_CONFIG"])
    with config.open("a") as f:
        f.write('impl_model="sonnet"\nimpl_effort="low"\nfix_model=""\nfix_effort=""\n')
    if stage == "fix" and mode == "target" and not cross_engine:
        # Exercise setup persistence before the later per-run override. The
        # saved record uses the legacy schema, which upgrades must still read.
        records = config.parent / "setup-probes/example"
        records.mkdir(parents=True)
        (records / "loop.json").write_text(json.dumps({
            "repo": "example/loop", "impl_engine": "claude", "model": "sonnet",
            "outcome": "pass", "verify_tools": ["python -m pytest:*"],
        }))
        setup = Path(__file__).parents[2] / "setup/setup.sh"
        result = subprocess.run(
            ["bash", str(setup), "write-config", "example/loop", "--login", "test-owner",
             "--permission-mode", "auto", "--verify-tool", "python -m pytest:*"],
            cwd=repo, env=env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
    prefix = "" if legacy else "impl-"
    flags = [f"--{prefix}model", "opus", f"--{prefix}effort", "high"] if override else []
    if cross_engine:
        flags += ["--fix-engine", "claude-ds"]
        env["DEEPSEEK_API_KEY"] = "fixture-key"
    if explicit:
        flags += ["--fix-model", "haiku", "--fix-effort", "max"]
    if mode != "queue":
        flags += ["#7" if stage == "implement" else "pr:7"]
    if mode == "loop":
        flags += ["--loop"]
    launcher = Path(__file__).parents[1] / "pr-pipeline.sh"
    env["PR_PIPELINE_HOME"] = str(Path(__file__).resolve().parents[3])
    stderr = repo / "route.stderr"
    proc = None
    marker = repo / ".claude/worktrees" / f"{kind}-7" / "dispatch.json"
    try:
        with stderr.open("w") as err:
            proc = subprocess.Popen(["bash", str(launcher), "tick", *flags], cwd=repo, env=env,
                                    stdout=err, stderr=err, start_new_session=True)
            deadline = time.monotonic() + 60
            # The shim signals after closing engine-route.json, but the controller
            # may still need to replace the launching lease with the PID.
            while True:
                if (repo / "engine-started").exists() and marker.exists():
                    engine_pid = json.loads(marker.read_text()).get("pid")
                    if engine_pid is not None:
                        break
                assert proc.poll() in (None, 0), stderr.read_text()
                assert time.monotonic() < deadline, stderr.read_text()
                time.sleep(0.05)
            route = json.loads((repo / "engine-route.json").read_text())
            launch, = launches(repo)
            assert engine_pid == launch["pgid"]
            argv = route["argv"]
            expected_model = "haiku" if explicit else "opus" if override else "sonnet"
            if cross_engine:
                expected_model = pipeline.effective_engine_model("claude-ds", "")
            assert argv[argv.index("--model") + 1] == expected_model
            assert route["effort"] == ("max" if explicit else "high" if override else "low")
            assert Path(route["cwd"]) == marker.parent
            assert (marker.parent / ".git").is_file()
            if mode != "loop":
                assert proc.wait(timeout=30) == 0, stderr.read_text()
    finally:
        # The local fixture exits cooperatively; wait for its wrapper to reap
        # it before stopping the controller, rather than signalling a stale PID.
        (repo / "engine-exit").touch()
        if (repo / "engine-started").exists():
            deadline = time.monotonic() + 10
            result = marker.parent / "result.json"
            while time.monotonic() < deadline and not (result.exists() and result.stat().st_size):
                time.sleep(0.05)
        if proc is not None and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)


@pytest.mark.parametrize("cli", [False, True])
def test_impl_settings_conflicts_refuse_public_tick_before_launch(smoke_repo, cli):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "implement"
    (repo / "label").write_text("ai:available")
    flags = ["--impl-model", "sonnet", "--model", "opus"] if cli else []
    if not cli:
        with Path(env["PR_PIPELINE_CONFIG"]).open("a") as f:
            f.write('impl_model="sonnet"\nmodel="opus"\n')
    result = subprocess.run(["bash", str(Path(__file__).parents[1] / "tick.sh"), *flags],
                            cwd=repo, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode != 0 and "conflict" in result.stderr
    assert not (repo / "engine-started").exists()
    assert not (repo / ".claude/worktrees/issue-7/dispatch.json").exists()
    assert (repo / "label").read_text() == "ai:available"


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize("stage", ["implement", "fix"])
def test_writer_shims_reject_extra_arguments_before_startup(smoke_repo, engine, stage):
    repo, env = smoke_repo
    argv = writer_command(engine, stage)
    argv.insert(-1 if engine == "codex" else len(argv), "--unexpected")
    result = run_writer_shim(repo, env, engine, stage, argv)
    assert_refused(repo, argv, result)
    assert not (repo / "engine-started").exists()


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize("stage", ["implement", "fix"])
def test_writer_shims_accept_supported_overrides(smoke_repo, engine, stage):
    repo, env = smoke_repo
    argv = writer_command(engine, stage)
    if engine == "claude" and stage == "fix":
        settings = Path(env["HOME"]) / "settings.json"
        value = argv.index("--settings") + 1
        settings.write_text(argv[value])
        argv[value] = str(settings)
    result = run_writer_shim(repo, env, engine, stage, argv)
    assert result.returncode == 0, result.stderr
    assert commands(repo)[0]["argv"] == argv
    assert (repo / "engine-started").exists()
    last = json.loads(result.stdout.splitlines()[-1])
    assert last["type"] == ("turn.completed" if engine == "codex" else "result")
    assert ("structured_output" in last) == (engine == "claude" and stage == "fix")


@pytest.mark.parametrize("engine, stage, replace, options", [
    ("codex", "implement", "", ["--sandbox", "workspace-write"]),
    ("codex", "fix", "", ["--model", "other"]),
    ("codex", "implement", "-c", ["-c", 'model_reasoning_effort="max"']),
    ("codex", "fix", "-c", ["-c", "unrelated=true"]),
    ("codex", "implement", "--model", ["--model", ""]),
    ("codex", "fix", "--model", ["--model"]),
    ("claude", "fix", "--json-schema", []),
    ("claude", "fix", "--json-schema", ["--json-schema", "{}"]),
    ("claude", "implement", "", ["--json-schema", "{}"]),
    ("claude", "fix", "", ["--settings", "{}"]),
    ("claude", "implement", "--settings", ["--settings", "[]"]),
    ("claude", "fix", "--plugin-dir", ["--plugin-dir", "relative"]),
    ("claude", "implement", "--model", ["--model", "--unexpected"]),
    ("claude", "fix", "--permission-mode", ["--permission-mode", "unknown"]),
    ("claude", "implement", "--allowedTools", ["--allowedTools", ""]),
    ("claude", "fix", "--allowedTools", ["--allowedTools", "Bash(git push *)"]),
    ("claude", "fix", "--plugin-dir", ["--plugin-dir", "/missing-plugin"]),
    ("claude", "fix", "--output-format", ["--output-format", "json"]),
])
def test_writer_shims_refuse_invalid_options(smoke_repo, engine, stage, replace, options):
    repo, env = smoke_repo
    argv = writer_command(engine, stage)
    if replace:
        start = argv.index(replace)
        argv[start:start + 2] = options
    else:
        start = len(argv) - int(engine == "codex")
        argv[start:start] = options
    result = run_writer_shim(repo, env, engine, stage, argv)
    assert_refused(repo, argv, result)
    assert not (repo / "engine-started").exists()


@pytest.mark.parametrize("name", ["gh", "git", "codex", "claude", "osascript"])
def test_shims_record_and_refuse_unknown_commands(smoke_repo, name):
    repo, env = smoke_repo
    argv = ["gh", "repo", "view", "unknown"] if name == "gh" else [name, "unknown"]
    result = subprocess.run(argv, cwd=repo, env=env, capture_output=True, timeout=5)
    assert result.returncode != 0
    assert json.loads((repo / "argv.jsonl").read_text())["argv"] == argv
    assert "unknown" in (repo / "unexpected").read_text()
    (repo / "unexpected").unlink()


@pytest.mark.parametrize("args", [
    ["pr", "view", "7", "--json", "labels,state", "--unexpected"],
    ["pr", "view", "7", "--json", "title", "-q", ".state"],
    ["pr", "view", "7", "--json", "author", "-q", ".author"],
    ["pr", "view", "7", "--json", "labels", "--json", "state"],
    ["pr", "view", "8", "--json", "labels,state"],
    ["pr", "view", "7", "--json", "unknown"],
    ["issue", "view", "8", "--json", "headRepositoryOwner"],
    ["issue", "list", "--label", "ai:implementing", "--state", "open", "--json", "number", "--extra"],
    ["issue", "list", "--label", "ai:implementing", "--state", "closed", "--json", "number"],
    ["issue", "list", "--label", "ai:implementing", "--state", "open", "--json", "headRefOid"],
])
def test_gh_rejects_unsupported_reads(smoke_repo, args):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:parked")
    (repo / "target-items.json").write_text(json.dumps({"issue:8": scope_item(8)}))
    argv = ["gh", *args, "--repo", "github.com/example/loop"]
    result = subprocess.run(argv, cwd=repo, env=env, capture_output=True, timeout=5)
    assert_refused(repo, argv, result)


@pytest.mark.parametrize(("argument", "replacement"), [
    ("number=7", "number=8"),
    ("owner=example", "owner=other"),
    ("name=loop", "name=other"),
    ("-F", "-f"),
    ("--paginate", "--unexpected"),
    ("query", "query=query { viewer { login } }"),
], ids=["number", "owner", "name", "number-type", "pagination", "query"])
@pytest.mark.parametrize("read", ["history", "pickup"])
def test_gh_rejects_unsupported_history(smoke_repo, read, argument, replacement):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:changes-requested")
    # A valid target for the shim, so only the guard can refuse PR #8.
    (repo / "target-items.json").write_text(json.dumps({"pr:8": scope_item(8, "ai:changes-requested")}))
    query = tick._COMMENT_HISTORY_QUERY if read == "history" else tick._PR_PICKUP_QUERY
    args = history_args(query)
    args[args.index("query=" + query if argument == "query" else argument)] = replacement
    assert_refused(repo, ["gh", *args], run_gh_shim(repo, env, *args))


@pytest.mark.parametrize(("query", "field"), [
    (tick._COMMENT_HISTORY_QUERY, "comments"),
    (tick._REVIEW_INPUT_QUERY, "reviews"),
], ids=["comments", "reviews"])
def test_gh_returns_only_requested_history(smoke_repo, graphql_read, query, field):
    _, env = smoke_repo
    page, = graphql_read(*history_args(query))
    pr = page["data"]["repository"]["pullRequest"]
    assert list(pr) == [field]
    nodes = pr[field]["nodes"]
    assert pr[field]["totalCount"] == len(nodes)
    if field == "comments":
        comment, = nodes
        assert comment["body"] == env["LOOP_TEST_REVIEW_BODY"]
        assert comment["createdAt"]
    else:
        assert nodes == []


@pytest.mark.parametrize("target", ["number=8", "id=OTHER"])
def test_gh_rejects_unknown_discussion_target(smoke_repo, graphql_read, target):
    repo, _ = smoke_repo
    with pytest.raises(discussion_context.ContextError):
        if target == "number=8":
            discussion_context.source_record(graphql_read, "example/loop", 8, "pullRequest")
        else:
            discussion_context.comments(graphql_read, "OTHER", "PullRequest")
    call, = commands(repo)
    assert target in call["argv"]
    assert repr(call["argv"]) in (repo / "unexpected").read_text()
    (repo / "unexpected").unlink()


@pytest.mark.parametrize("available", [True, False], ids=["available", "goals"])
def test_gh_queue_supplies_only_requested_fields_for_the_configured_author(smoke_repo, available):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "implement"
    (repo / "label").write_text("ai:available")
    query = tick._AVAILABLE_QUERY if available else tick._GOAL_QUEUE_QUERY
    args = ["api", "graphql", "--hostname", "github.com", "-f", "query=" + query,
            "-f", "owner=example", "-f", "name=loop", "-f", "login=test-owner"]
    if available:
        args += ["-f", "label=ai:available"]
    other = ["login=another" if arg == "login=test-owner" else arg for arg in args]
    assert_refused(repo, ["gh", *other], run_gh_shim(repo, env, *other))
    result = run_gh_shim(repo, env, *args)
    result.check_returncode()
    issue, = json.loads(result.stdout)["data"]["repository"]["issues"]["nodes"]
    assert issue["number"] == 7 and issue["author"]["login"] == "test-owner"
    if available:
        assert set(issue) == {"number", "title", "author"}
    else:
        assert set(issue) == {"id", "number", "state", "author", "labels", "subIssuesSummary", "subIssues"}
        assert issue["subIssuesSummary"]["total"] == 0 and not issue["subIssues"]["nodes"]
        assert issue["labels"]["nodes"] == [{"name": "ai:available"}]


def test_gh_requires_the_complete_issue_pickup_query(smoke_repo):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "implement"
    (repo / "label").write_text("ai:available")
    args = ["api", "graphql", "--hostname", "github.com", "-f", "query=" + tick._ISSUE_PICKUP_QUERY,
            "-f", "owner=example", "-f", "name=loop", "-F", "number=7"]
    incomplete = args.copy()
    incomplete[5] = incomplete[5].replace("stateReason", "")
    assert_refused(repo, ["gh", *incomplete], run_gh_shim(repo, env, *incomplete))
    result = run_gh_shim(repo, env, *args)
    result.check_returncode()
    issue = json.loads(result.stdout)["data"]["repository"]["issue"]
    assert issue["number"] == 7 and issue["issueDependenciesSummary"]["totalBlockedBy"] == 0
    assert issue["timelineItems"]["nodes"][0]["actor"]["login"] == "test-owner"
    assert issue["closedByPullRequestsReferences"]["nodes"] == []


@pytest.mark.parametrize("number", [8, 7, 9])
def test_gh_issue_pickup_is_bound_to_the_selected_target(smoke_repo, number):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:fixing")
    (repo / "target-items.json").write_text(json.dumps({"issue:8": scope_item(8), "pr:9": scope_item(9)}))
    args = ["api", "graphql", "--hostname", "github.com", "-f", "query=" + tick._ISSUE_PICKUP_QUERY,
            "-f", "owner=example", "-f", "name=loop", "-F", f"number={number}"]
    result = run_gh_shim(repo, env, *args)
    if number != 8:
        assert_refused(repo, ["gh", *args], result)
        return
    result.check_returncode()
    assert json.loads(result.stdout)["data"]["repository"]["issue"]["number"] == 8


@pytest.mark.parametrize("state", ["OPEN", "CLOSED"])
def test_gh_issue_pickup_projects_the_open_closing_pr(smoke_repo, state):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:fixing")
    issue = {**scope_item(8), "closedByPullRequestsReferences": [{
        "number": 9, "id": "PR_9", "url": "https://github.com/example/loop/pull/9",
        "repository": {"name": "loop", "owner": {"login": "example"}},
    }]}
    (repo / "target-items.json").write_text(json.dumps({
        "issue:8": issue, "pr:9": {**scope_item(9), "state": state},
    }))
    result = run_gh_shim(repo, env, "api", "graphql", "--hostname", "github.com",
                         "-f", "query=" + tick._ISSUE_PICKUP_QUERY,
                         "-f", "owner=example", "-f", "name=loop", "-F", "number=8")
    result.check_returncode()
    evidence = json.loads(result.stdout)["data"]["repository"]["issue"]
    open_pr = {"number": 9, "state": "OPEN", "repository": {"nameWithOwner": "example/loop"}}
    nodes = [open_pr] if state == "OPEN" else []
    assert evidence["closedByPullRequestsReferences"] == {"totalCount": len(nodes), "nodes": nodes}


def test_gh_returns_pickup_evidence_for_the_requested_pr(graphql_read):
    page, = graphql_read(*history_args(tick._PR_PICKUP_QUERY))
    pr = page["data"]["repository"]["pullRequest"]
    assert set(pr) == {"number", "state", "labels", "timelineItems"}
    assert (pr["number"], pr["state"]) == (7, "OPEN")
    event, = pr["timelineItems"]["nodes"]
    assert event["label"]["name"] == "ai:changes-requested"
    assert event["actor"]["login"] == "test-owner"


def test_gh_discussion_source_excludes_connections(graphql_read):
    record = discussion_context.source_record(graphql_read, "example/loop", 7, "pullRequest")
    assert set(record) == {
        "id", "url", "title", "body", "author", "createdAt", "updatedAt", "lastEditedAt",
        "editor", "includesCreatedEdit", "number", "repository", "timelineItems",
    }


@pytest.mark.parametrize(("args", "expected"), [
    (["pr", "view", "7", "--json", "title"], {"title": "Loop fixture"}),
    (["pr", "view", "7", "--json", "headRepositoryOwner"], {"headRepositoryOwner": {"login": "example"}}),
    (["issue", "view", "8", "--json", "state"], {"state": "OPEN"}),
    (["pr", "list", "--label", "ai:fixing", "--state", "open", "--json", "number"], [{"number": 7}]),
])
def test_gh_returns_only_requested_fields(smoke_repo, args, expected):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:fixing")
    (repo / "target-items.json").write_text(json.dumps({"issue:8": scope_item(8, "ai:ready-for-human")}))
    result = subprocess.run(["gh", *args, "--repo", "github.com/example/loop"],
                            cwd=repo, env=env, capture_output=True, check=True, timeout=5)
    assert json.loads(result.stdout) == expected


@pytest.mark.parametrize("damaged", ["dispatch.json", "argv.jsonl"])
def test_cleanup_reaps_live_group_before_reporting_damaged_evidence(smoke_repo, damaged):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "implement"
    (repo / "label").write_text("ai:available")
    subprocess.run(["bash", str(Path(__file__).parents[1] / "tick.sh"), "#7"],
                   cwd=repo, env=env, capture_output=True, check=True, timeout=60)
    deadline = time.monotonic() + 10
    while not (repo / "engine-started").exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    launch, = launches(repo)
    assert os.getpgid(launch["pid"]) == launch["pgid"]
    marker = repo / ".claude/worktrees/issue-7/dispatch.json"
    path = marker if damaged == "dispatch.json" else repo / "argv.jsonl"
    original = path.read_bytes()
    try:
        path.write_bytes(b"{" if path == marker else original + b"{")
        with pytest.raises(AssertionError, match=damaged):
            cleanup_engines(repo)
        # A fresh waitpid here could hide a failure to reap the engine.
        assert not exists_pid(-launch["pgid"])
    finally:
        path.write_bytes(original)  # Keep the fixture finalizer usable on failure.


def test_git_probe_keeps_target_tip_separate_from_pr_head(loop_repo):
    repo, env = loop_repo
    target = env["LOOP_TEST_SHA"]
    # A new PR commit must not advance main on the simulated server.
    subprocess.run([env["LOOP_TEST_GIT"], "commit", "--allow-empty", "-qm", "PR change"],
                   cwd=repo, env=env, check=True, timeout=5)
    env["LOOP_TEST_SHA"] = subprocess.check_output(
        [env["LOOP_TEST_GIT"], "rev-parse", "HEAD"], cwd=repo, env=env, text=True, timeout=5,
    ).strip()
    assert env["LOOP_TEST_SHA"] != target
    tip = subprocess.check_output(
        ["git", "ls-remote", "--refs", "origin", "refs/heads/main"],
        cwd=repo, env=env, text=True, timeout=5,
    )
    assert tip == target + "\trefs/heads/main\n"


def test_git_probe_only_reads_the_fixture_head(smoke_repo):
    repo, env = smoke_repo
    check = ["git", "ls-remote", "--exit-code", "origin"]
    result = subprocess.run([*check, "HEAD"], cwd=repo, env=env, capture_output=True,
                            text=True, timeout=5, check=True)
    assert result.stdout == env["LOOP_TEST_SHA"] + "\tHEAD\n"
    refused = subprocess.run([*check, "other"], cwd=repo, env=env, capture_output=True, timeout=5)
    assert refused.returncode != 0 and "other" in (repo / "unexpected").read_text()
    (repo / "unexpected").unlink()


@pytest.mark.parametrize("fail_watcher", [False, True], ids=["wake-request", "timer-fallback"])
def test_target_loop_mutex_and_wake_request(smoke_repo, fail_watcher):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "fix"
    label = repo / "label"
    label.write_text("ai:parked")
    # Use the shortest supported heartbeat. A quiet nonterminal target
    # must keep waiting even at the queue's one-heartbeat stop threshold.
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write("loop_heartbeat_seconds=60\nloop_quiescent_stop_after=1\n")
    root = repo / ".claude/worktrees"
    request = root / ".tick-state/wake-request"
    with running_loop(repo, env, "pr:7", fail_watcher=fail_watcher) as (proc, stderr):
        first, = wait_for(lambda: cadence_lines(stderr), proc, stderr, timeout=90)
        started = time.monotonic()
        assert "stop=false" in first and "not terminal" in first and "waiting" in first
        interval = next_wake(first)
        before = (repo / "calls.jsonl").read_bytes()
        contender = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("tick.py")), "pr:7"],
            cwd=repo, env=env, capture_output=True, text=True, timeout=15,
        )
        assert contender.returncode == tick.LOCK_HELD_EXIT_CODE, contender.stderr
        assert "lock held" in contender.stderr
        assert (repo / "calls.jsonl").read_bytes() == before
        if fail_watcher:
            (repo / "fail-watcher").touch()
            wait_for(lambda: "wake_watcher_failed" in tick_log_text(repo), proc, stderr, timeout=20)
            assert "wake watcher stopped: RuntimeError: fixture failure" in stderr.read_text()

        label.write_text("ai:ready-for-human")
        request.touch()
        if fail_watcher:
            wait_for(lambda: len(cadence_lines(stderr)) == 2, proc, stderr, timeout=90)
            assert request.exists(), "failed watcher unexpectedly consumed the request"
            # Startup times in the JSONL log have one-second resolution.
            # Check tick start, since a slow HARVEST can hide an early wake.
            entries = tick_entries(repo)
            first_end, _ = [e["ts"] for e in entries if e["action"] == "tick_complete"]
            _, retry = [e["ts"] for e in entries if e["action"] == "startup_context"]
            assert interval <= retry - first_end <= interval + 2, stderr.read_text()
        else:
            early_tick(proc, stderr, 2, first, started)
            assert not request.exists()
        assert proc.wait(timeout=10) == 0, stderr.read_text()
        _, final = cadence_lines(stderr)
        assert "stop=true" in final and "ai:ready-for-human" in final
        assert not (root / ".tick-state/loop.json").exists()


def test_reviewer_loop_harvests_atomic_completion(smoke_repo):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "review"
    (repo / "label").write_text("ai:revised")
    worktree = repo / ".claude/worktrees/pr-7"
    with running_loop(repo, env, "pr:7") as (proc, stderr):
        first, = wait_for(lambda: cadence_lines(stderr), proc, stderr, timeout=90)
        started = time.monotonic()
        assert "in-flight" in first, first + tick_log_text(repo)
        marker = json.loads((worktree / "dispatch.json").read_text())
        assert marker["pgid"] == marker["pid"]
        wait_for(lambda: (repo / "engine-started").exists(), proc, stderr, timeout=10)
        assert not (worktree / "completion.json").exists()
        assert not (worktree / "review.json").exists()
        (repo / "engine-exit").touch()
        second = early_tick(proc, stderr, 2, first, started)
        assert "stop=true" in second and "ai:ready-for-human" in second
        assert proc.wait(timeout=10) == 0, stderr.read_text()
        assert (repo / "label").read_text() == "ai:ready-for-human"
        assert not (worktree / "dispatch.json").exists()
        archive = worktree.parent / ".harvest-evidence" / f"pr-7-{marker['dispatch_id']}"
        envelope = json.loads((archive / "completion.json").read_text())
        assert envelope["dispatch_id"] == marker["dispatch_id"]
        assert envelope["wrapper_pid"] == marker["pid"]
        assert envelope["result_valid"] and envelope["exit_status"] == 0
        assert json.loads((archive / "review.json").read_text())["verdict"] == "ready_for_human"
        assert edits(repo, "pr") == [
            ("ai:revised", "ai:reviewing"), ("ai:reviewing", "ai:ready-for-human"),
        ]
        launch, = launches(repo)
        assert launch["argv"][0] == "codex" and launch["ppid"] == marker["pid"]
        assert any(e["action"] == "harvest" and e["dispatch_id"] == marker["dispatch_id"]
                   for e in tick_entries(repo))
        assert "No changes requested." in (repo / "posted-comment.md").read_text()


def test_killed_wrapper_retains_custody_until_orphan_exits(smoke_repo):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "review"
    (repo / "label").write_text("ai:revised")
    root = repo / ".claude/worktrees"
    path = root / "pr-7/dispatch.json"
    with running_loop(repo, env, "pr:7") as (proc, stderr):
        first, = wait_for(lambda: cadence_lines(stderr), proc, stderr, timeout=90)
        started = time.monotonic()
        assert "in-flight" in first, first + tick_log_text(repo)
        marker = json.loads(path.read_text())
        wrapper = marker["pid"]
        wait_for(lambda: (repo / "engine-started").exists(), proc, stderr, timeout=10)
        launch, = launches(repo)
        assert launch["argv"][0] == "codex" and launch["ppid"] == wrapper
        child = launch["pid"]
        assert child != wrapper == marker["pgid"] == os.getpgid(child)
        os.kill(wrapper, signal.SIGKILL)
        wait_for(lambda: not exists_pid(wrapper), proc, stderr, timeout=20)
        # Once the watcher reaps the wrapper, allow a full further scan and
        # the debounce floor. A premature nudge would already start a tick.
        time.sleep(tick.WAKE_WATCH_POLL_SECONDS + tick.LOOP_NUDGE_FLOOR_SECONDS)
        assert sum(e["action"] == "startup_context" for e in tick_entries(repo)) == 1
        assert cadence_lines(stderr) == [first]
        assert os.getpgid(child) == wrapper

        # Force HARVEST and DISPATCH to reconsider the dead wrapper now.
        request = root / ".tick-state/wake-request"
        request.touch()
        second = early_tick(proc, stderr, 2, first, started)
        nudged = time.monotonic()
        assert not request.exists()
        assert "1 in-flight" in second and "stop=false" in second
        assert json.loads(path.read_text()) == marker
        assert not (path.parent / "completion.json").exists()
        assert edits(repo, "pr") == [("ai:revised", "ai:reviewing")]
        assert launches(repo) == [launch]
        assert review_actions(repo, marker) == [("leave", "live")]
        assert os.getpgid(child) == wrapper

        # The same scan must now notice death. With no envelope the next
        # tick reverts the stale attempt, then launches exactly one retry.
        (repo / "engine-started").unlink()
        release = repo / f"release-{child}"
        release.touch()
        wait_for(lambda: group_gone(wrapper), proc, stderr, timeout=10)
        # A zombie also answers a group probe. Only a live orphan can
        # acknowledge a release issued after the forced tick.
        assert not release.exists(), "orphan did not acknowledge release"
        third = early_tick(proc, stderr, 3, second, nudged)
        assert "1 in-flight" in third
        retry = json.loads(path.read_text())
        assert retry["dispatch_id"] != marker["dispatch_id"]
        assert edits(repo, "pr") == [
            ("ai:revised", "ai:reviewing"), ("ai:reviewing", "ai:revised"),
            ("ai:revised", "ai:reviewing"),
        ]
        assert review_actions(repo, marker) == [("leave", "live"), ("revert", "stale")]
        wait_for(lambda: (repo / "engine-started").exists(), proc, stderr, timeout=10)
        original, replacement = launches(repo)
        assert original == launch and replacement["pgid"] == retry["pgid"]


@pytest.mark.parametrize("stage", ["implement", "fix"])
@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_real_loop_wakes_after_child_exit_before_emitted_cadence(smoke_repo, stage, engine):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = stage
    env["LOOP_TEST_ENGINE"] = engine
    if engine == "codex":
        codex = Path(env["PATH"].split(os.pathsep)[0]) / "codex"
        write_peer(codex, ENGINE_SHIM, guarded=True)
        with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
            config.write('impl_engine="codex"\n')
    kind = "issue" if stage == "implement" else "pr"
    (repo / "label").write_text(
        "ai:available" if stage == "implement" else "ai:changes-requested"
    )
    marker_path = repo / ".claude/worktrees" / f"{kind}-7/dispatch.json"
    with running_loop(repo, env, "#7" if kind == "issue" else "pr:7") as (proc, stderr):
        first, = wait_for(lambda: cadence_lines(stderr), proc, stderr, timeout=90)
        started = time.monotonic()
        marker = json.loads(marker_path.read_text())
        assert marker["stage"] == stage and marker["pgid"] == marker["pid"]
        wait_for(lambda: (repo / "engine-started").exists(), proc, stderr, timeout=15)
        # Keep the engine live through one production watcher interval.
        time.sleep(tick.WAKE_WATCH_POLL_SECONDS + 0.5)
        assert cadence_lines(stderr) == [first]
        assert marker_path.exists()
        (repo / "engine-exit").touch()
        second = early_tick(proc, stderr, 2, first, started)
        assert "stop=true" in second and proc.wait(timeout=10) == 0, stderr.read_text()
        assert (repo / "label").read_text() == "ai:needs-human-decision"
        assert not marker_path.exists(), "harvest must consume the completed fixture"
        launch, = launches(repo)
        assert launch["argv"][0] == engine and launch["pgid"] == marker["pgid"]
        initial, active = (("ai:available", "ai:implementing") if stage == "implement"
                           else ("ai:changes-requested", "ai:fixing"))
        assert edits(repo, kind) == [(initial, active), (active, "ai:needs-human-decision")]
        entries = tick_entries(repo)
        assert any(
            entry["action"] == "harvest" and entry["stage"] == stage
            and entry["details"] == {"classify_state": "complete", "identity": "dead"}
            for entry in entries
        )
        assert any(
            entry["action"] == "engine_result_summary"
            and entry["details"]["sentinel"] == "NEEDS_HUMAN_DECISION"
            for entry in entries
        )


@pytest.mark.parametrize("stage", ["implement", "fix"])
def test_real_launch_records_the_os_start_time_identity_reads(smoke_repo, stage):
    # macOS reports start time in whole seconds. A wall-clock stamp taken after
    # spawn can sit more than the 1s tolerance away and read as PID reuse.
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = stage
    kind = "issue" if stage == "implement" else "pr"
    (repo / "label").write_text(
        "ai:available" if stage == "implement" else "ai:changes-requested"
    )
    marker_path = repo / ".claude" / "worktrees" / f"{kind}-7" / "dispatch.json"
    dispatch = subprocess.run(
        ["bash", str(Path(__file__).parents[1] / "tick.sh"),
         "#7" if kind == "issue" else "pr:7"],
        cwd=repo, env=env, text=True, capture_output=True, timeout=90,
    )
    assert dispatch.returncode == 0, dispatch.stderr
    marker = json.loads(marker_path.read_text())
    engine_pid = marker["pid"]
    # Read the live engine the way the tick does, from a separate process:
    # this suite's guard hides other processes' start times in-process.
    live_start = json.loads(subprocess.run(
        [sys.executable, process_control.__file__, "get-start-time",
         "--pid", str(engine_pid)],
        capture_output=True, text=True, check=True, timeout=30,
    ).stdout)["start_time"]
    if live_start is None:
        pytest.skip("process start time is unreadable on this host")
    assert marker["start_time"] == live_start


@pytest.mark.parametrize("label", ["ai:ready-for-human", "ai:needs-human-decision", "ai:max-iterations"])
def test_targeted_one_shot_stops_on_first_terminal_tick(smoke_repo, label):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text(label)
    result = subprocess.run(
        ["bash", str(Path(__file__).parents[1] / "tick.sh"), "pr:7"],
        cwd=repo, env=env, capture_output=True, text=True, timeout=90,
    )
    (repo / "terminal-proof.stderr").write_text(result.stderr)
    assert result.returncode == 0, result.stderr
    cadence = [line for line in result.stderr.splitlines() if line.startswith("tick-cadence:")]
    assert len(cadence) == 1, result.stderr
    assert "stop=true" in cadence[0], cadence[0]
    assert "pr #7" in cadence[0] and label in cadence[0], cadence[0]
    assert not (repo / "engine-started").exists()


@pytest.mark.parametrize("target", ["pr:8", "#8"])
def test_real_target_loop_stops_on_next_tick_with_unrelated_engine_live(smoke_repo, target):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:changes-requested")
    script = str(Path(__file__).parents[1] / "tick.sh")
    marker_path = repo / ".claude/worktrees/pr-7/dispatch.json"
    proc = None
    stderr = repo / "target-loop.stderr"
    try:
        dispatch = subprocess.run(["bash", script, "pr:7"], cwd=repo, env=env,
                                  text=True, capture_output=True, timeout=90)
        (repo / "dispatch.stderr").write_text(dispatch.stderr)
        assert dispatch.returncode == 0, dispatch.stderr
        marker = json.loads(marker_path.read_text())
        engine_pid = marker["pid"]
        terminal_number = 8 if target == "pr:8" else 9
        targets = {
            "pr:8": scope_pr(env, 8, "ai:parked"),
            "pr:9": scope_pr(env, 9, "ai:parked"),
            "issue:8": {**scope_item(8), "closedByPullRequestsReferences": [{
                "number": 9, "id": "PR_9", "url": "https://github.com/example/loop/pull/9",
                "repository": {"name": "loop", "owner": {"login": "example"}},
            }]},
        }
        target_file = repo / "target-items.json"
        target_file.write_text(json.dumps(targets))
        with stderr.open("w") as err:
            proc = subprocess.Popen(["bash", script, "--loop", target], cwd=repo, env=env,
                                    stdout=err, stderr=err, start_new_session=True)
            wait_for(lambda: cadence_lines(stderr), proc, stderr, timeout=90)
            first = cadence_lines(stderr)[0]
            started = time.monotonic()
            # On failure, show the loop's own log: the cadence line alone
            # cannot say why the live fixture engine was not counted.
            assert "stop=false" in first and "in-flight" in first, (
                first + "\n" + tick_log_text(repo)
            )
            # The emitted cadence is the loop decision; no second target
            # read can change this tick after the summary appears.
            targets[f"pr:{terminal_number}"].update(
                labels=[{"name": "ai:ready-for-human"}], baseRefName="main",
                headRefName="fix", headRefOid=env["LOOP_TEST_SHA"], isCrossRepository=False,
            )
            replacement = repo / "target-items.new"
            replacement.write_text(json.dumps(targets))
            replacement.replace(target_file)
            request = repo / ".claude/worktrees/.tick-state/wake-request"
            request.touch()
            early_tick(proc, stderr, 2, first, started)
            assert not request.exists()
            proc.wait(timeout=10)
        assert proc.returncode == 0, stderr.read_text()
        lines = cadence_lines(stderr)
        assert len(lines) == 2, stderr.read_text()
        assert "stop=true" in lines[-1] and "ai:ready-for-human" in lines[-1]
        assert f"pr #{terminal_number}" in lines[-1]
        reason = lines[-1].split('reason="', 1)[1][:-1]
        assert f"tick: {reason}" in stderr.read_text()
        entries = [json.loads(line) for log in (repo / ".claude/worktrees/.tick-log").glob("*.jsonl")
                   for line in log.read_text().splitlines()]
        assert any(entry["action"] == "loop_target_stop" and entry["reason"] == reason for entry in entries)
        assert marker_path.exists(), "target stop must retain unrelated engine custody"
        os.kill(engine_pid, 0)
        assert not (repo / "unexpected").exists()
    finally:
        if proc is not None and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)


def test_real_alternating_target_ticks_and_queue_keep_separate_streaks(smoke_repo):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:parked")
    (repo / "target-items.json").write_text(json.dumps({
        "pr:8": scope_pr(env, 8, "ai:parked"),
    }))
    script = str(Path(__file__).parents[1] / "tick.sh")
    # A pre-upgrade count has no attributable scope and must not be reused.
    legacy = repo / ".claude/worktrees/.tick-state/quiescent-counter.txt"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("99")
    for target in ("pr:7", "pr:8", "pr:7", "pr:8", "pr:7"):
        result = subprocess.run(["bash", script, target], cwd=repo, env=env,
                                text=True, capture_output=True, timeout=90)
        assert result.returncode == 0, result.stderr
        assert "stop=false" in result.stderr and "not terminal" in result.stderr
    counters = repo / ".claude/worktrees/.tick-state/quiescent-counters"
    assert (counters / "pr-7.txt").read_text() == "3"
    assert (counters / "pr-8.txt").read_text() == "2"
    assert not (counters / "queue.txt").exists()
    for stop in (False, False, True):
        result = subprocess.run(["bash", script], cwd=repo, env=env,
                                text=True, capture_output=True, timeout=90)
        assert result.returncode == 0, result.stderr
        assert f"stop={str(stop).lower()}" in result.stderr
    assert (counters / "pr-7.txt").read_text() == "3"
    assert (counters / "pr-8.txt").read_text() == "2"


@pytest.mark.parametrize("mode", [[], ["--loop"]], ids=["one-shot", "native-loop"])
def test_terminal_tick_uses_its_reported_decision_when_later_reads_fail(smoke_repo, mode):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "fix"
    env["LOOP_TEST_FAIL_AFTER_OBSERVATION"] = "1"
    (repo / "label").write_text("ai:parked")
    (repo / "target-items.json").write_text(json.dumps({
        "pr:8": dict(scope_item(8, "ai:ready-for-human"), baseRefName="main",
                     headRefName="fix", headRefOid=env["LOOP_TEST_SHA"], isCrossRepository=False),
    }))
    stderr = run_until_reported_stop(repo, env, [*mode, "pr:8"])
    lines = [line for line in stderr.splitlines() if line.startswith("tick-cadence:")]
    assert len(lines) == 1 and "stop=true" in lines[0], stderr
    reason = lines[0].split('reason="', 1)[1][:-1]
    if mode:
        assert f"tick: {reason}" in stderr
        entries = [json.loads(line) for log in (repo / ".claude/worktrees/.tick-log").glob("*.jsonl")
                   for line in log.read_text().splitlines()]
        assert any(e["action"] == "loop_target_stop" and e["reason"] == reason for e in entries)
    assert len((repo / "target-observations").read_text().splitlines()) == 1


def test_issue_tick_does_not_finish_when_selected_closing_pr_is_abandoned(smoke_repo):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "fix"
    env["LOOP_TEST_ABANDON_CLOSING_PR"] = "1"
    (repo / "label").write_text("ai:parked")
    (repo / "target-items.json").write_text(json.dumps({
        "issue:8": {**scope_item(8), "closedByPullRequestsReferences": [{
            "number": 9, "id": "PR_9", "url": "https://github.com/example/loop/pull/9",
            "repository": {"name": "loop", "owner": {"login": "example"}},
        }]},
        "pr:9": scope_pr(env, 9, "ai:ready-for-human"),
    }))
    result = subprocess.run(
        ["bash", str(Path(__file__).parents[1] / "tick.sh"), "#8"],
        cwd=repo, env=env, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stderr.splitlines() if line.startswith("tick-cadence:")]
    assert len(lines) == 1 and "stop=false" in lines[0], result.stderr
    assert "state unknown" in lines[0]


def test_real_queue_loop_consumes_the_reported_stop_from_a_retained_streak(smoke_repo):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "fix"
    (repo / "label").write_text("ai:parked")
    counter = repo / ".claude/worktrees/.tick-state/quiescent-counters/queue.txt"
    counter.parent.mkdir(parents=True)
    counter.write_text("2")
    stderr = run_until_reported_stop(repo, env, ["--loop"])
    lines = [line for line in stderr.splitlines() if line.startswith("tick-cadence:")]
    assert len(lines) == 1 and "stop=true" in lines[0], stderr
    assert "loop stopped after consecutive quiescent heartbeats" in stderr
    assert counter.read_text() == "3"


def test_real_queue_nudge_does_not_satisfy_one_heartbeat_limit(smoke_repo):
    repo, env = smoke_repo
    env["LOOP_TEST_STAGE"] = "fix"
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write("loop_quiescent_stop_after=1\n")
    (repo / "label").write_text("ai:changes-requested")
    script = str(Path(__file__).parents[1] / "tick.sh")
    stderr = repo / "nudged-queue.stderr"
    counter = repo / ".claude/worktrees/.tick-state/quiescent-counters/queue.txt"
    proc = None
    try:
        with stderr.open("w") as err:
            proc = subprocess.Popen(
                ["bash", script, "--loop"], cwd=repo, env=env,
                stdout=err, stderr=err, start_new_session=True,
            )
            wait_for(lambda: cadence_lines(stderr), proc, stderr, timeout=90)
            started = time.monotonic()
            wait_for(lambda: (repo / "engine-started").exists(), proc, stderr, timeout=90)
            assert "in-flight" in cadence_lines(stderr)[0]
            assert counter.read_text() == "0"
            (repo / "engine-exit").touch()
            quiet = early_tick(proc, stderr, 2, cadence_lines(stderr)[0], started)
            assert "stop=false" in quiet and "heartbeat 0/1" in quiet, stderr.read_text()
            assert counter.read_text() == "0"
            assert proc.poll() is None
            assert "loop stopped after consecutive quiescent heartbeats" not in stderr.read_text()
            # End this wait without spending a real 1800-second heartbeat.
            # A subsequent one-shot tick is a qualifying observation.
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
            assert proc.returncode == 0
        result = subprocess.run(
            ["bash", script], cwd=repo, env=env,
            capture_output=True, text=True, timeout=90,
        )
        assert result.returncode == 0, result.stderr
        assert "stop=true" in result.stderr and "heartbeat 1/1" in result.stderr
        assert counter.read_text() == "1"
    finally:
        if proc is not None and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)


# --- Helpers ---


def writer_command(engine, stage):
    if engine == "codex":
        return codex_write_wrapper.engine_argv(model="test-model", effort="high")
    schema = json.dumps(pipeline.fixer_reports.schema(), separators=(",", ":")) if stage == "fix" else ""
    skills = tick.FIXER_SKILLS if stage == "fix" else tick.IMPLEMENTER_SKILLS
    grants = tick._engine_allowed_tools(("Bash(python -m pytest:*)",))
    return tick.claude_engine_argv(
        "claude", permission_mode="dontAsk",
        allowed_tools=grants + "".join(f" Skill(pr-pipeline:{name})" for name in skills),
        model="sonnet", settings='{"env": {}}', skill_plugin=str(Path(__file__).resolve().parents[3]),
        json_schema=schema,
    )


def run_writer_shim(repo, env, engine, stage, argv):
    env.update(LOOP_TEST_STAGE=stage, LOOP_TEST_ENGINE=engine)
    if engine == "codex":
        write_peer(repo.parent / "bin/codex", ENGINE_SHIM, guarded=True)
    work = repo / ".claude/worktrees" / ("issue-7" if stage == "implement" else "pr-7")
    subprocess.run([env["LOOP_TEST_GIT"], "worktree", "add", "--detach", str(work), "HEAD"],
                   cwd=repo, env=env, check=True, capture_output=True, timeout=10)
    (work / "dispatch.json").write_text(json.dumps({
        "state": "launching", "dispatch_id": "test", "head_sha": env["LOOP_TEST_SHA"],
        "report_protocol_version": pipeline.fixer_reports.VERSION, "review_sha256": "a" * 64,
        "review_handoff": {"finding_refs": ["F1"]},
    }))
    (repo / "engine-exit").touch()
    return subprocess.run(argv, cwd=work, env=env, capture_output=True, start_new_session=True, timeout=10)


def run_gh_shim(repo, env, *args):
    # GraphQL uses POST. Run only the local Python fixture, with the suite's
    # backstop against invoking the real gh unchanged.
    return subprocess.run([sys.executable, repo.parent / "bin/gh", *args],
                          cwd=repo, env=env, capture_output=True, timeout=5)


def assert_refused(repo, argv, result):
    assert result.returncode != 0 and not result.stdout
    assert commands(repo)[0]["argv"] == argv
    assert repr(argv) in (repo / "unexpected").read_text()
    (repo / "unexpected").unlink()


def history_args(query):
    return ["api", "graphql", "--hostname", "github.com", "--paginate", "--slurp",
            "-f", "query=" + query, "-f", "owner=example", "-f", "name=loop", "-F", "number=7"]


@contextmanager
def running_loop(repo, env, target, *, fail_watcher=False):
    stderr = repo / "tick.stderr"
    controller = Path(__file__).with_name("tick.py")
    command = [sys.executable, str(controller)]
    if fail_watcher:
        # Fail only the advisory scan. Keep the real thread, mutex, timer,
        # wake file and tick, even when malformed markers become recoverable.
        command = [sys.executable, "-c", FAIL_WATCHER, str(controller.parent)]
    with stderr.open("w") as err:
        proc = subprocess.Popen(
            [*command, "--loop", target],
            cwd=repo, env=env, stdout=err, stderr=err, start_new_session=True,
        )
        try:
            yield proc, stderr
        finally:
            (repo / "engine-exit").touch()
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=5)


def next_wake(line):
    return int(re.search(r"next_wake=(\d+)", line).group(1))


def early_tick(proc, stderr, count, previous, started):
    interval = next_wake(previous)
    remaining = started + interval - time.monotonic()
    wait_for(lambda: len(cadence_lines(stderr)) >= count, proc, stderr, timeout=min(remaining, 90))
    elapsed = time.monotonic() - started
    assert elapsed < interval, stderr.read_text()
    print(f"tick {count} after {elapsed:.2f}s of {interval}s")
    return cadence_lines(stderr)[count - 1]


def exists_pid(pid):
    # The suite stubs process_control for other PIDs. Probe our own fixture
    # directly. A denied probe cannot prove that the process or group exited.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def group_gone(pgid):
    # Reap only adopted children of this fixture's process group.
    try:
        while os.waitpid(-pgid, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        pass
    return not exists_pid(-pgid)


def tick_entries(repo):
    return [json.loads(line) for line in tick_log_text(repo).splitlines() if line]


def review_actions(repo, marker):
    # A confirmed label edit can follow a reconciliation decision. Only
    # decisions classify the process that held this dispatch.
    return [(e["action"], e["details"]["classify_state"]) for e in tick_entries(repo)
            if e["phase"] == "harvest" and e["dispatch_id"] == marker["dispatch_id"]
            and "classify_state" in e.get("details", {})]


def launches(repo, *, errors=None):
    return [c for c in commands(repo, errors=errors)
            if c["argv"][:2] in (["codex", "exec"], ["claude", "-p"])]


def edits(repo, kind):
    transitions = []
    for command in commands(repo):
        call = command["argv"]
        if call[0] == "gh" and call[2:3] == ["edit"]:
            assert call[1:4] == [kind, "edit", "7"]
            transitions.append((call[call.index("--remove-label") + 1],
                                call[call.index("--add-label") + 1]))
    return transitions


def commands(repo, *, errors=None):
    # Normal assertions require a complete log. Teardown must also recover
    # valid launches beside a torn write.
    log = repo / "argv.jsonl"
    records = []
    try:
        lines = log.read_bytes().splitlines()
    except FileNotFoundError:
        return []
    except OSError as exc:
        if errors is None:
            raise
        errors.append(f"{log}: {exc}")
        return []
    for number, line in enumerate(lines, 1):
        try:
            record = json.loads(line)
            if not isinstance(record, dict) or not isinstance(record.get("argv"), list):
                raise ValueError("invalid command record")
            records.append(record)
        except (ValueError, RecursionError) as exc:
            if errors is None:
                raise
            errors.append(f"{log}:{number}: {exc}")
    return records


def cleanup_engines(repo):
    # A marker can already be archived or replaced. Keep every observed group,
    # including the previous attempt when a test forces redispatch.
    errors = []
    groups = set()

    def remember(group, source):
        if type(group) is int and 1 < group < 2**31 and group != os.getpgrp():
            groups.add(group)
        else:
            errors.append(f"{source}: unsafe fixture process group {group!r}")

    try:
        (repo / "engine-exit").touch()
    except OSError as exc:
        errors.append(str(exc))
    for launch in launches(repo, errors=errors):
        remember(launch.get("pgid"), "argv.jsonl")
    for path in (repo / ".claude/worktrees").glob("*/dispatch.json"):
        try:
            marker = json.loads(path.read_text())
            if not isinstance(marker, dict):
                raise ValueError("invalid dispatch marker")
            if marker.get("state") == "launching" and "pgid" not in marker:
                continue
            if marker.get("pgid") != marker.get("pid"):
                raise ValueError("dispatch PID and group disagree")
            remember(marker.get("pgid"), path)
        except (OSError, ValueError, RecursionError) as exc:
            errors.append(f"{path}: {exc}")
    for sig in (None, signal.SIGTERM, signal.SIGKILL):
        if sig:
            for group in groups:
                try:
                    os.killpg(group, sig)
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    errors.append(f"signal {sig} to group {group}: {exc}")
        deadline = time.monotonic() + 3
        while groups and time.monotonic() < deadline:
            groups = {group for group in groups if not group_gone(group)}
            if groups:
                time.sleep(0.05)
    if groups:
        errors.append(f"fixture process groups survived teardown: {groups}")
    assert not errors, "\n".join(errors)


def write_peer(path, code, *, guarded=False):
    if path.name == "git":
        git = shutil.which("git")
        assert git
        code = f"git = {git!r}\n" + code
        if guarded:
            # The guard must also record local commands, so forward them here
            # instead of bypassing Python through the shell shim.
            code = FORWARD_LOCAL_GIT.replace("GIT", repr(git)) + code
        else:
            offline = path.with_name("git-offline")
            write_git_shim(path, git, offline)
            path = offline
    if guarded:
        code = "import guard\n" + code
    # The Git and GitHub shims use only the standard library. Skip site
    # discovery on every invocation, leaving engine and tick startup alone.
    flags = " -S" if path.name in {"git", "git-offline", "gh"} else ""
    path.write_text(f"#!{sys.executable}{flags}\n" + code)
    path.chmod(0o755)


def write_git_shim(shim, git, offline):
    """Forward local commands without starting Python for every Git read."""
    # Git options can precede the command. Match the same whole arguments as
    # the remote shim, including when a worker has a scrubbed environment.
    shim.write_text(f'''#!/bin/sh
for arg in "$@"; do
    case "$arg" in
        fetch|push|ls-remote) exec {shlex.quote(str(offline))} "$@" ;;
    esac
done
exec {shlex.quote(git)} "$@"
''')
    shim.chmod(0o755)


def make_loop_repo(tmp_path, *, guarded=False):
    """Return a consumer checkout and an explicit shim-only environment."""
    repo = tmp_path / "consumer"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    isolated = {"HOME": str(home), "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0", "TMPDIR": str(tmp_path)}
    git = shutil.which("git")
    assert git
    for args in (
        ["init", "-b", "main"],
        ["config", "user.email", "fixture@example.invalid"],
        ["config", "user.name", "Fixture"],
        ["commit", "--allow-empty", "-m", "fixture"],
        ["remote", "add", "origin", "https://github.com/example/loop.git"],
        ["update-ref", "refs/remotes/origin/main", "HEAD"],
        ["update-ref", "refs/remotes/origin/fix", "HEAD"],
    ):
        subprocess.run([git, *args], cwd=repo, env=isolated, check=True, capture_output=True, timeout=10)
    sha = subprocess.check_output(
        [git, "rev-parse", "HEAD"], cwd=repo, env=isolated, text=True, timeout=10,
    ).strip()
    seed_managed_pr(repo, "example/loop", 7, sha)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    smoke = Path(__file__).with_name("smoke")
    reviewer = VERSION_SHIM
    if guarded:
        # Pin the fixture's grants, installed skills and report schema before
        # dispatch. The guard checks the invocation before ENGINE_SHIM runs.
        (tmp_path / "writer.json").write_text(json.dumps({
            "tools": tick._engine_allowed_tools(("Bash(python -m pytest:*)",)),
            "plugin": str(Path(__file__).resolve().parents[3]),
            "implement": tick.IMPLEMENTER_SKILLS, "fix": tick.FIXER_SKILLS,
            "schema": json.dumps(pipeline.fixer_reports.schema(), separators=(",", ":")),
        }))
        shutil.copyfile(smoke / "guard.py", bin_dir / "guard.py")
        reviewer = (smoke / "reviewer.py").read_text()
    for name, source in (("gh", GH_SHIM), ("git", GIT_SHIM), ("claude", ENGINE_SHIM),
                         ("codex", reviewer), ("osascript", "")):
        write_peer(bin_dir / name, source, guarded=guarded)
    config = home / "operator.toml"
    config.write_text(
        '[operator]\nlogin="test-owner"\n[repos."example/loop"]\n'
        'mission_control=false\n'
        'base_ref="main"\nverify_tools=["python -m pytest:*"]\n'
    )
    # Explicit environment keeps credentials and operator overrides out of the
    # fixture. Every executable that could contact a service is a local shim.
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(home),
        "PR_PIPELINE_CONFIG": str(config), "PIPELINE_REPO": "example/loop",
        "LOOP_TEST_ROOT": str(repo), "LOOP_TEST_GIT": git, "LOOP_TEST_SHA": sha,
        "LOOP_TEST_PR_HEAD": "pull/7/head",
        "LOOP_TEST_LABELS": json.dumps(sorted(pipeline.WORKFLOW_LABELS)),
        "LOOP_TEST_REVIEW_MARKER": pipeline.REVIEW_MARKER,
        "LOOP_TEST_REVIEW_BODY": pipeline.render_review_comment(
            verdict="changes_requested", base_sha=sha, head_sha=sha,
            findings=[{"severity": "major", "file": "app.py:1", "summary": "Fix fixture"}],
        ),
    }
    # Other CLI suites import loop_repo and supply their own shims, Python
    # discovery settings or disposable Git transport for publication tests.
    if guarded:
        env.update(isolated)
        env.update(PATH=f"{bin_dir}:{isolated['PATH']}", PR_PIPELINE_PYTHON=sys.executable)
    assert all(shutil.which(name, path=env["PATH"]) == str(bin_dir / name)
               for name in ("gh", "git", "codex", "claude", "osascript"))
    assert subprocess.check_output(
        [git, "rev-parse", "--show-toplevel"], cwd=repo, env=env, text=True, timeout=10,
    ).strip() == str(repo.resolve())
    return repo, env


def run_until_reported_stop(repo, env, args):
    """Allow slow CLI startup, then require prompt exit after the cadence line."""
    stderr = repo / "stop.stderr"
    with stderr.open("w") as err:
        proc = subprocess.Popen(
            ["bash", str(Path(__file__).parents[1] / "tick.sh"), *args],
            cwd=repo, env=env, stdout=err, stderr=err, start_new_session=True,
        )
        try:
            wait_for(lambda: cadence_lines(stderr), proc, stderr, timeout=90)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pytest.fail("tick stayed alive after its reported stop:\n" + stderr.read_text())
            assert proc.returncode == 0, stderr.read_text()
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)
    return stderr.read_text()


def install_remote_head(bin_dir, remote="origin"):
    """Supply a remote HEAD for CLI fixtures without a Git server."""
    real_git = shutil.which("git")
    git = bin_dir / "git"
    git.write_text(f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
if args == ["ls-remote", "--exit-code", {remote!r}, "HEAD"]:
    print("a" * 40 + "\\tHEAD")
    sys.exit(0)
os.execv({real_git!r}, ["git", *args])
""")
    git.chmod(0o755)


def scope_pr(env, number, label):
    return dict(scope_item(number, label), headRefOid=env["LOOP_TEST_SHA"],
                headRefName="fix", baseRefName="main", isCrossRepository=False)


def scope_item(number, label=None):
    return {"number": number, "title": "Scope fixture", "state": "OPEN", "author": {"login": "test-owner"},
            "labels": [] if label is None else [{"name": label}]}


def tick_log_text(repo):
    return "\n".join(
        log.read_text() for log in sorted((repo / ".claude/worktrees/.tick-log").glob("*.jsonl"))
    )


def cadence_lines(path):
    return [line for line in path.read_text().splitlines() if line.startswith("tick-cadence:")]


def wait_for(predicate, proc, stderr, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        # A terminal loop can exit immediately after emitting the line we
        # need. Read the output after polling so a final write cannot race us.
        exited = proc.poll() is not None
        value = predicate()
        if value:
            return value
        assert not exited, stderr.read_text()
        time.sleep(0.05)
    pytest.fail("loop observation timed out:\n" + stderr.read_text())


FAIL_WATCHER = '''
from pathlib import Path
import sys

sys.path.insert(0, sys.argv.pop(1))
import tick

scan = tick._scan_finished_engines


def scan_or_fail(seen):
    if Path("fail-watcher").exists():
        raise RuntimeError("fixture failure")
    return scan(seen)


tick._scan_finished_engines = scan_or_fail
raise SystemExit(tick.main(**tick.parse_cli_args(sys.argv[1:])))
'''


FORWARD_LOCAL_GIT = '''
import os, sys
if not {"fetch", "push", "ls-remote"}.intersection(sys.argv[1:]):
    os.execv(GIT, [GIT, *sys.argv[1:]])
'''

GIT_SHIM = '''
import os, sys
args = sys.argv[1:]
if args == ["ls-remote", "--exit-code", "origin", "HEAD"]:
    print(os.environ.get("LOOP_TEST_SHA", "a" * 40) + "\\tHEAD")
    sys.exit(0)
if args == ["ls-remote", "--refs", "origin", "refs/heads/main"] and not os.environ.get("LOOP_TEST_REMOTE"):
    # Match the tracking ref that the simulated fetch below leaves in place.
    import subprocess
    target = subprocess.check_output(
        [os.environ["LOOP_TEST_GIT"], "-C", os.environ["LOOP_TEST_ROOT"],
         "show-ref", "--verify", "--hash", "refs/remotes/origin/main"], text=True,
    ).strip()
    print(target + "\\trefs/heads/main")
    sys.exit(0)
if "fetch" in args:
    branch = args[-1].removeprefix("+").partition(":")[0].removeprefix("refs/heads/")
    if os.environ.get("LOOP_TEST_FETCH_REMOTE"):
        if args[-1] == "pull/7/head":
            args[-1], branch = "refs/heads/fix", "fix"
        if os.environ.get("FAIL_FETCH") == branch:
            sys.exit(128)
        # Route only the transport to the bare server. Let Git apply the
        # caller's refspec and the checkout's actual remote.origin.fetch.
        route = "url." + os.environ["LOOP_TEST_REMOTE"] + ".insteadOf=https://github.com/example/loop.git"
        os.environ.update(GIT_CONFIG_COUNT="0", GIT_ALLOW_PROTOCOL="file")
        os.execv(git, [git, "-c", route, *args])
    # Remote refs were seeded in the real local git repository.
    assert args[-2] == "origin" and branch in ("main", "fix", os.environ.get("LOOP_TEST_PR_HEAD")), args
    sys.exit(0)
if "push" in args or "ls-remote" in args:
    import subprocess
    args[args.index("origin")] = os.environ["LOOP_TEST_REMOTE"]
    if "push" in args and "LOOP_TEST_CREATE_RACE" in os.environ:
        # A concurrent creator wins between ls-remote and the leased push.
        subprocess.run([git, "push", *args[-2:]], check=True)
        if os.environ["LOOP_TEST_CREATE_RACE"] == "rejected":
            sys.exit(1)
    subprocess.run([git, *args], check=True)
    if "push" in args:
        import json
        from pathlib import Path
        root = Path(os.environ["LOOP_TEST_ROOT"])
        with (root / "pushes.jsonl").open("a") as log:
            log.write(json.dumps(args) + "\\n")
        head, ref = args[-1].split(":")
        (root / "published-head").write_text(head)
        if ref == "refs/heads/fix":
            subprocess.run([git, "update-ref", "refs/remotes/origin/fix", head], check=True)
        if (root / "interrupt-push").exists():
            os.kill(os.getppid(), 9)
    sys.exit(0)
raise AssertionError(args)
'''

VERSION_SHIM = '''
import sys
assert sys.argv[1:] == ["--version"], sys.argv
print("codex-cli 0.142.5")
'''

ENGINE_SHIM = '''
import json, os, sys, time
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.171.0")
    raise SystemExit(0)
root = Path(os.environ["LOOP_TEST_ROOT"])
engine = os.environ.get("LOOP_TEST_ENGINE", "claude")
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps([engine, *sys.argv[1:]]) + "\\n")
(root / "engine-route.json").write_text(json.dumps({
    "terminal_routes": sorted({"ORCA_PANE_KEY", "CMUX_SURFACE_ID"}.intersection(os.environ)),
    "background_writer": os.getenv("PR_PIPELINE_BACKGROUND_WRITER"),
    "argv": sys.argv[1:], "effort": os.environ.get("CLAUDE_CODE_EFFORT_LEVEL"), "cwd": os.getcwd(),
}))
(root / "engine-started").touch()
(root / "engine-effort").write_text(os.environ.get("CLAUDE_CODE_EFFORT_LEVEL", ""))
deadline = time.monotonic() + 120
while not (root / "engine-exit").exists():
    if time.monotonic() > deadline:
        sys.exit("fixture release timed out")
    time.sleep(0.02)
result = "Offline completion fixture\\nNEEDS_HUMAN_DECISION"
event = {"type": "result", "is_error": False}
if os.environ["LOOP_TEST_STAGE"] == "fix":
    marker = json.loads(Path("dispatch.json").read_text())
    report = {
        "report_protocol_version": marker["report_protocol_version"],
        "dispatch_id": marker["dispatch_id"], "pinned_head": marker["head_sha"],
        "published_head": marker["head_sha"], "review_sha256": marker["review_sha256"],
        "outcome": "NEEDS_HUMAN_DECISION", "revision_summary": "Offline completion fixture.",
        "findings": [{"reference": ref, "disposition": "unresolved",
                      "assessment": "This fixture requests an owner decision.",
                      "evidence": "No implementation work was attempted.",
                      "change": "The owner must resolve the finding."}
                     for ref in marker["review_handoff"]["finding_refs"]],
        "verification": "No checks run by this fixture.", "verification_status": "unavailable",
        "verification_waiver": "", "documentation": "No documentation changed.",
        "remaining_work": "Owner decision required."}
    result = json.dumps(report)
    if "--json-schema" in sys.argv:
        event["structured_output"] = report
event["result"] = result
if engine == "codex":
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": result}}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 5}}), flush=True)
else:
    print(json.dumps(event), flush=True)
'''

GH_SHIM = PICKUP_SHIM + '''
import json, os, sys
from pathlib import Path
root = Path(os.environ["LOOP_TEST_ROOT"])
a = sys.argv[1:]
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps(["gh", *a]) + "\\n")
kind = "issue" if os.environ["LOOP_TEST_STAGE"] == "implement" else "pr"
fields = a[a.index("--json") + 1].split(",") if "--json" in a else []
label = (root / "label").read_text()
item = {"number": 7, "title": "Loop fixture", "body": "Fixture contract",
        "state": (root / "pr-state").read_text() if (root / "pr-state").exists() else "OPEN",
        "author": {"login": "test-owner"},
        "labels": [{"name": name} for name in label.splitlines()], "baseRefName": "main", "headRefName": "fix",
        "headRefOid": os.environ["LOOP_TEST_SHA"], "isCrossRepository": False,
        "headRepositoryOwner": {"login": "example"},
        "headRepository": {"name": "loop", "nameWithOwner": "example/loop"},
        "closingIssuesReferences": [], "closedByPullRequestsReferences": [], "statusCheckRollup": [],
        "comments": [{"body": os.environ["LOOP_TEST_REVIEW_BODY"]}]}
if (root / "live-body").exists():
    item["body"] = (root / "live-body").read_text()
if (root / "published-head").exists():
    item["headRefOid"] = (root / "published-head").read_text()
    if a[:2] == ["pr", "view"] and "--json" in a and "headRefOid" in a[a.index("--json") + 1]:
        if os.environ.get("LOOP_TEST_INVALID_CONFIRMATION") and "headRepositoryOwner" in a[a.index("--json") + 1]:
            print("{")
            sys.exit(0)
        if (root / "confirm-once").exists() and "headRepositoryOwner" in a[a.index("--json") + 1]:
            (root / "confirm-once").unlink()
        else:
            item.update(json.loads(os.environ.get("LOOP_TEST_POST_PUSH_PR", "{}")))
result = None
if a == ["--version"]:
    print("gh version 2.75.0"); sys.exit(0)
elif a[:2] == ["repo", "view"] and "defaultBranchRef" in a:
    result = {"defaultBranchRef": {"name": "main"}}
elif a[:2] == ["api", "repos/example/loop/branches/fix"]:
    result = {"name": "fix", "protected": (root / "protected").exists(), "commit": {"sha": item["headRefOid"]}}
elif a[:2] == ["api", "graphql"] and "label=ai:available" in a:
    entry = {key: item[key] for key in ("number", "title", "author")}
    result = available_page([entry] if kind == "issue" and item["state"] == "OPEN" and "ai:available" in label.splitlines() else [])
elif a[:2] == ["api", "graphql"] and "login=test-owner" in a:
    entry = {key: item[key] for key in ("number", "state", "author")}
    entry.update(id="ISSUE:7",
                 labels={"nodes": item["labels"], "totalCount": len(item["labels"]), "pageInfo": {"hasNextPage": False}},
                 subIssuesSummary={"total": 0},
                 subIssues={"nodes": [], "totalCount": 0, "pageInfo": {"hasNextPage": False}})
    result = available_page([entry] if kind == "issue" and item["state"] == "OPEN" else [])
elif a[:2] == ["api", "graphql"] and any("blockedBy(" in arg for arg in a):
    number = int(a[-1].split("=", 1)[1])
    targets = {} if number == 7 else json.loads((root / "target-items.json").read_text())
    issue = item if number == 7 else targets["issue:%d" % number]
    assert issue["number"] == number
    result = issue_page(issue, "example/loop")
    # Match the pickup query's open-only filter and field selection, even
    # when the target expansion read on the same issue also returns id/url.
    open_prs = []
    for ref in issue.get("closedByPullRequestsReferences", []):
        pr = targets["pr:%d" % ref["number"]]
        assert pr["number"] == ref["number"]
        if pr["state"] == "OPEN":
            repo = ref["repository"]
            open_prs.append({"number": ref["number"], "state": "OPEN",
                             "repository": {"nameWithOwner": repo["owner"]["login"] + "/" + repo["name"]}})
    result["data"]["repository"]["issue"]["closedByPullRequestsReferences"] = {
        "totalCount": len(open_prs), "nodes": open_prs,
    }
elif a[:2] == ["api", "graphql"] and any("LABELED_EVENT" in value for value in a):
    if (root / "fail-pickup").exists():
        sys.exit(1)
    number = int(a[-1].split("=", 1)[1])
    pr = item if number == 7 else json.loads((root / "target-items.json").read_text())["pr:%d" % number]
    events = json.loads((root / "label-events.json").read_text()) if (root / "label-events.json").exists() else None
    result = pickup_pages(number, [x["name"] for x in pr["labels"]], "test-owner", pr["state"], events)
elif a[:2] == ["api", "graphql"]:
    assert a[2:4] == ["--hostname", "github.com"]
    values = dict(value.split("=", 1) for value in a if "=" in value)
    query = " ".join(values["query"].split())
    payload = json.loads((root / "context.json").read_text()) if (root / "context.json").exists() else {
        "pr": item, "issues": {"example/loop#7": {"body": "Original issue"}}}
    # Other CLI suites use this shim without the loop guard. They can supply
    # linked issues from other repositories, but the PR is always the same.
    if "--slurp" in a or "pullRequest(number:" in query:
        assert (values["owner"], values["name"], values["number"]) == ("example", "loop", str(item["number"]))
    def attributed(record, identity):
        if record == "read-failure":
            sys.exit(1)
        source = {"id": identity, "url": "https://github.com/example/loop/" + identity,
                  "title": "Fixture title", "author": {"login": "test-owner"},
                  "lastEditedAt": None, "editor": None, "includesCreatedEdit": False,
                  "repository": {"nameWithOwner": repository}, "number": int(values["number"]),
                  "timelineItems": {"nodes": [], "filteredCount": 0},
                  "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-02T00:00:00Z", **record}
        return {key: source[key] for key in ("id", "url", "title", "body", "author", "createdAt", "updatedAt",
            "lastEditedAt", "editor", "includesCreatedEdit", "number", "repository", "timelineItems")}
    discussion = payload.get("discussion", {})
    pr_pages = discussion.get("PR", {})
    if "comments" not in pr_pages:
        bodies = [item["comments"][0]["body"]]
        if (root / "reports.json").exists():
            bodies = json.loads((root / "reports.json").read_text())
        elif (root / "posted-comment.md").exists():
            bodies.append((root / "posted-comment.md").read_text())
        pr_pages["comments"] = [[body if isinstance(body, dict) else {
            "id": str(i), "url": "https://example.invalid/" + str(i),
            "body": body, "author": {"login": "test-owner"}, "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z", "lastEditedAt": None, "editor": None,
            "includesCreatedEdit": False} for i, body in enumerate(bodies)]]
    if "--slurp" in a:
        field, = [name for name in ("comments", "reviews") if name + "(first:" in query]
        # Both controller traversals see the same records, even after a concurrent change.
        entries = [node for page in pr_pages.get(field, []) for node in page]
        entries = payload.get("after_discussion", {}).get(field, entries)
        result = []
        for start in range(0, len(entries) or 1, 100):
            nodes = entries[start:start + 100]
            result.append({"data": {"repository": {"pullRequest": {field: {
                "totalCount": len(entries), "nodes": nodes, "pageInfo": {
                    "hasNextPage": start + 100 < len(entries), "endCursor": str(start) if nodes else None}}}}}})
    elif "query Source" in query:
        source_kind = "pullRequest" if "pullRequest(number:" in query else "issue"
        repository = values["owner"] + "/" + values["name"]
        if source_kind == "pullRequest":
            record = attributed(payload["pr"], "PR")
        else:
            key = repository + "#" + values["number"]
            record = attributed(payload["issues"][key], "ISSUE:" + key)
        result = {"data": {"repository": {source_kind: record}}}
    else:
        identity = values["id"]
        fields = ("comments",)
        if " on PullRequest " in query:
            assert identity == "PR"
            fields = ("closingIssuesReferences", "reviewThreads", "reviews", "comments")
        elif " on Issue " in query:
            assert identity in {"ISSUE:" + key for key in payload["issues"]}
        else:
            assert " on PullRequestReviewThread " in query
            threads = discussion.get("PR", {}).get("reviewThreads", [])
            assert any(thread["id"] == identity for page in threads for thread in page)
        field, = [name for name in fields if name + "(first:" in query]
        if field == "closingIssuesReferences":
            pages = [payload["pr"].get(field)]
        else:
            pages = (pr_pages if identity == "PR" else discussion.get(identity, {})).get(field, [[]])
        index = int(values.get("cursor", "0"))
        nodes = pages[index]
        if nodes == "read-failure":
            print("EXCLUDED-page-error", file=sys.stderr)
            sys.exit(1)
        result = {"data": {"node": {field: {"nodes": nodes,
            "totalCount": sum(len(p) for p in pages if isinstance(p, list)), "pageInfo": {
            "hasNextPage": index + 1 < len(pages), "endCursor": str(index + 1)}}}}}
elif a[0] == "api" and "/labels?" in a[1]:
    result = [[{"name": name} for name in json.loads(os.environ["LOOP_TEST_LABELS"])]]
elif a[:2] in (["issue", "list"], ["pr", "list"]):
    result = [item] if a[0] == kind and "--label" in a and a[a.index("--label") + 1] in label.splitlines() and item["state"] == "OPEN" else []
elif a[:2] in (["issue", "view"], ["pr", "view"]) and a[2] != "7":
    targets = json.loads((root / "target-items.json").read_text())
    item = targets[f"{a[0]}:{a[2]}"]
    assert str(item["number"]) == a[2]
    if "closedByPullRequestsReferences" in a and (root / "hide-closing-once").exists():
        (root / "hide-closing-once").unlink()
        item["closedByPullRequestsReferences"] = []
    if a[0] == "pr" and any(arg.startswith("labels,state") for arg in a):
        if os.environ.get("LOOP_TEST_FAIL_AFTER_OBSERVATION") and (root / "target-observations").exists():
            sys.exit(1)
        if os.environ.get("LOOP_TEST_ABANDON_CLOSING_PR"):
            item["state"] = "CLOSED"
    result = item
elif a[:2] == [kind, "view"]:
    if fields[:2] == ["labels", "state"]:
        item.update(json.loads(os.environ.get("LOOP_TEST_OBSERVATION", "{}")))
        if "LOOP_TEST_LATE_BASE" in os.environ:
            import subprocess
            subprocess.run([os.environ["LOOP_TEST_GIT"], "--git-dir", os.environ["LOOP_TEST_REMOTE"],
                            "update-ref", "refs/heads/main", os.environ["LOOP_TEST_LATE_BASE"]], check=True)
    if fields == ["headRefOid", "body"]:
        if (root / "late-head").exists():
            (root / "published-head").write_text("c" * 40)
        if (root / "late-hold").exists():
            (root / "label").write_text("ai:needs-human-decision")
    if "body" in fields and (root / "published-head").exists() and (root / "fail-retarget").exists():
        item["baseRefName"] = "other"
    result = item
elif a[:2] == ["pr", "edit"] and "--body-file" in a:
    if (root / "fail-body").exists():
        sys.exit(1)
    (root / "live-body").write_text(Path(a[a.index("--body-file") + 1]).read_text())
    sys.exit(0)
elif a[:2] == [kind, "edit"]:
    if "--add-label" in a:
        (root / "label").write_text(a[a.index("--add-label") + 1])
    else:
        removed = {a[i+1] for i, flag in enumerate(a) if flag == "--remove-label"}
        assert removed, a
        (root / "label").write_text("\\n".join(name for name in label.splitlines() if name not in removed))
    sys.exit(0)
elif a[:2] == [kind, "comment"]:
    if "--body-file" in a:
        (root / "posted-comment.md").write_text(Path(a[a.index("--body-file") + 1]).read_text())
        if os.environ.get("LOOP_TEST_ECHO_REVIEW"):
            history = root / "reports.json"
            history.write_text(json.dumps(json.loads(history.read_text()) + [(root / "posted-comment.md").read_text()]))
    print("https://example.invalid/comment/1"); sys.exit(0)
else:
    (root / "unexpected").write_text(repr(a))
    raise AssertionError(a)
if a[0] in ("issue", "pr") and a[1] in ("list", "view"):
    def project(record):
        return {field: record[field] for field in fields}
    result = [project(row) for row in result] if a[1] == "list" else project(result)
if "-q" in a:
    query = a[a.index("-q") + 1]
    if query == ".[].number":
        print("\\n".join(str(x["number"]) for x in result))
    elif query == ".labels[].name":
        print("\\n".join(x["name"] for x in result["labels"]))
    elif query.startswith(".") and query[1:] in result:
        print(result[query[1:]])
    else:
        (root / "unexpected").write_text(query)
        raise AssertionError(query)
else:
    print(json.dumps(result))
if a[:2] == ["pr", "view"] and a[2] != "7" and any(arg.startswith("labels,state") for arg in a):
    with (root / "target-observations").open("a") as log:
        log.write(json.dumps(result) + "\\n")
'''
