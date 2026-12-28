"""Opt-in review check: operator policy, request limits, evidence binding and isolation."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

import pipeline
import process_control
import review_check
import review_check_runner
import tick
from test_review_reports import report_repo, run_report_tick  # noqa: F401
from test_smoke_loop import loop_repo  # noqa: F401

IMAGE = "python@sha256:" + "a" * 64
HEAD, BASE = "1" * 40, "2" * 40


# --- Fixtures ---


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path / "repo")


@pytest.fixture(scope="session")
def image():
    """Run against a local, already pulled Python image. Never pull one."""
    if not shutil.which("docker"):
        pytest.skip("needs Docker")
    tag = os.environ.get("PR_PIPELINE_TEST_IMAGE", "python:3.13-slim-bookworm")
    found = subprocess.run(["docker", "image", "inspect", "-f", "{{.Id}}", tag],
                           capture_output=True, text=True, timeout=20)
    if found.returncode:
        pytest.skip(f"needs a running Docker daemon and a local {tag} image")
    return found.stdout.strip()


# --- Operator policy ---


def test_policy_is_off_without_an_explicit_true():
    for table in (None, {}, {"image": IMAGE}, {"enabled": False, "image": 3}):
        assert review_check.parse_policy(table) == (None, "")


def test_policy_accepts_operator_commands_and_limits():
    policy, problem = review_check.parse_policy(policy_table(seconds=60))
    assert problem == ""
    assert policy.commands["probe"] == ("python", "-m", "pytest", "{test}")
    assert (policy.seconds, policy.fail_exits) == (60, (1,))


@pytest.mark.parametrize("change", [
    {"enabled": "yes"},
    {"image": "python:3.13"},                       # a tag can move between runs
    {"commands": {}},
    {"commands": {"Bad Id": ["true"]}},
    {"commands": {"shell": "pytest -q"}},           # argv only, never a shell string
    {"ready": []},
    {"seconds": 5},
    {"seconds": 600},                               # a silent tool call must stay under the stall floor
    {"seconds": True},
    {"memory_mb": 0},
    {"processes": 100000},
    {"storage_mb": -1},
    {"fail_exits": [0]},                            # success can never also mean failure
    {"fail_exits": [127]},                          # reserved for a missing command
    {"test_path": "../escape.py"},
    {"test_path": "/etc/passwd"},
    {"test_path": "."},
    {"test_path": ".git/hooks/post-checkout"},
    {"test_path": ""},                              # {test} has nowhere to go
    {"network": True},                              # no such permission exists
])
def test_policy_rejects_unsafe_or_malformed_values(change):
    policy, problem = review_check.parse_policy({**policy_table(), **change})
    assert policy is None and problem


@pytest.mark.parametrize("body, enabled, warned", [
    ("", False, False),
    ('[repos."a/b".review_check]\nenabled = true\nimage = "{image}"\nready = ["true"]\n'
     '[repos."a/b".review_check.commands]\nunit = ["true"]\n', True, False),
    ('[repos."a/b".review_check]\nenabled = true\nimage = "latest"\n', False, True),
    # A project joins the pilot by name. Shared defaults cannot enrol one.
    ('[defaults.review_check]\nenabled = true\nimage = "{image}"\nready = ["true"]\n'
     '[defaults.review_check.commands]\nunit = ["true"]\n', False, True),
])
def test_resolver_keeps_the_pilot_off_unless_the_repository_opts_in(
        monkeypatch, tmp_path, body, enabled, warned):
    path = tmp_path / "config.toml"
    path.write_text('[operator]\nlogin = "me"\n' + body.replace("{image}", IMAGE))
    monkeypatch.setenv("PR_PIPELINE_CONFIG", str(path))
    config = pipeline.resolve_config("a/b")
    assert (config.review_check is not None) is enabled
    assert any("review_check" in w for w in config.warnings) is warned
    assert not config.errors, "a pilot typo keeps the normal review; it never stops the tick"


# --- The one request ---


@pytest.mark.parametrize("change", [
    {"command_id": "rm"},
    {"command_id": ["unit"]},
    {"question": ""},
    {"question": "x" * 501},
    {"expected_head": "maybe"},
    {"extra": "argv"},
    {"test_file": "x"},                             # unit has no {test} slot
    {"command_id": "probe"},                        # {test} needs a file
    {"command_id": "probe", "test_file": "x" * (review_check.TEST_FILE_LIMIT + 1)},
    {"command_id": "probe", "test_file": "a\0b"},
    {"command_id": "probe", "test_file": "\ud800"},
])
def test_request_outside_the_policy_is_refused(change):
    request, problem = review_check.validate_request(policy(), {**ask(), **change})
    assert request is None and problem


def test_request_resolves_only_operator_arguments():
    request, problem = review_check.validate_request(
        policy(), ask(command_id="probe", test_file="def test_x(): pass\n"))
    assert problem == ""
    assert request["argv"] == ["python", "-m", "pytest", "tests/test_review_probe.py"]
    assert request["test_sha256"] == review_check.digest("def test_x(): pass\n")


def test_launch_approves_one_tool_and_no_commands(tmp_path):
    job = make_job(tmp_path)
    flags = review_check.launch_flags(job, tmp_path / "check", python="/py thon")
    settings = flags[1::2]
    assert set(flags[::2]) == {"-c"}
    prefix = f"mcp_servers.{review_check.SERVER}."
    assert all(value.startswith(prefix) for value in settings)
    assert prefix + 'enabled_tools=["run_check"]' in settings
    assert prefix + 'tools.run_check.approval_mode="approve"' in settings
    # A runner that cannot start must not take the normal review down with it.
    assert prefix + "required=false" in settings
    assert not any("approval_policy" in value or "sandbox" in value for value in settings)


# --- Evidence binding ---


def test_unused_or_disabled_check_needs_no_container_runtime(tmp_path):
    job = make_job(tmp_path, docker="/nonexistent/docker")
    write_job(tmp_path, job)
    assert settle(tmp_path, job).status == "unused"
    assert review_check.settle(tmp_path / "absent", marker(), "a/b").status == "off"
    # State left by an older dispatch says nothing about a review without the tool.
    assert review_check.settle(tmp_path / "check", marker(dispatch_id="review-7-2"), "a/b").status == "off"


def test_finished_evidence_is_accepted_for_its_own_dispatch(tmp_path):
    job = make_job(tmp_path)
    write_job(tmp_path, job)
    write_record(tmp_path, job)
    settled = settle(tmp_path, job)
    assert settled.status == "observed", settled
    line = review_check.audit_line(settled)
    assert "`unit`" in line and "head failed" in line and "diff base passed" in line


@pytest.mark.parametrize("status, request_, result", [
    ("inconclusive", None, {"status": "inconclusive", "reason": "The head result is flaky."}),
    ("refused", {}, {"status": "refused", "reason": "Unknown command ID."}),
])
def test_a_check_without_an_observation_keeps_the_normal_review(tmp_path, status, request_, result):
    job = make_job(tmp_path)
    write_job(tmp_path, job)
    record = write_record(tmp_path, job)
    if status == "inconclusive":
        result = {**{key: value for key, value in record["result"].items()
                     if key not in ("head", "base", "matches_expectation")}, **result}
    write_record(tmp_path, job, request=record["request"] if request_ is None else request_, result=result)
    settled = settle(tmp_path, job)
    assert (settled.status, settled.reason) == (status, result["reason"])
    assert review_check.audit_line(settled) == ""


@pytest.mark.parametrize("path, value", [
    (("result", "head", "sha"), BASE),                  # issue #329: false attribution
    (("result", "head", "outcome"), "passed"),          # issue #329: a published pass with exits [1, 1]
    (("result", "base", "sha"), HEAD),
    (("result", "base", "outcome"), "failed"),
    (("result", "head", "exits"), [0, 0]),
    (("result", "head", "exits"), [127, 127]),          # a missing command is not a failed test
    (("result", "head", "exits"), [1, 0]),
    (("result", "head", "exits"), [1]),
    (("result", "head", "exits"), [1, 1, 1]),
    (("result", "head", "exits"), [True, True]),
    (("result", "matches_expectation"), False),
    (("result", "image"), "python@sha256:" + "b" * 64),
    (("result", "argv"), ["true"]),
    (("result", "environment_sha256"), "0" * 64),
    (("result", "status"), "inconclusive"),
    (("result", "status"), "made up"),
    (("request", "test_sha256"), "a" * 64),             # `unit` takes no reviewer test
    (("request", "command_id"), "probe"),
    (("request", "command_id"), ["unit"]),
    (("request", "expected_head"), "passed"),
    (("request", "question"), "Is another claim true?"),
    (("job_sha256",), "0" * 64),
    (("dispatch_id",), "review-7-older"),
    (("state",), "unknown"),
    (("result",), None),
])
def test_one_contradictory_field_invalidates_the_evidence(tmp_path, path, value):
    job = make_job(tmp_path, docker=fake_docker(tmp_path, ""))
    write_job(tmp_path, job)
    record = write_record(tmp_path, job)
    assert settle(tmp_path, job).status == "observed", "the unchanged record is the control"
    (tmp_path / "check" / review_check.RECORD).write_text(json.dumps(changed(record, path, value)))
    settled = settle(tmp_path, job)
    assert settled.status == "invalid" and settled.reason
    assert review_check.audit_line(settled) == ""


def test_no_malformed_field_escapes_or_breaks_settlement(tmp_path, monkeypatch):
    """Harvest settles before its own error handler, so nothing here may raise."""
    monkeypatch.setattr(review_check, "_run", lambda *args, **kw: "")
    job = make_job(tmp_path)
    write_job(tmp_path, job)
    write_record(tmp_path, job)
    # These describe the run. No published fact or decision derives from them.
    notes = {("result", "seconds"), ("result", "changed_test_inputs"), ("result", "changed_test_inputs_omitted")}
    for name in (review_check.JOB, review_check.CLAIM, review_check.RECORD):
        path = tmp_path / "check" / name
        original = json.loads(path.read_text())
        for field in fields(original):
            for value in (None, True, 7, "x", [], {}, [["x"]], {"x": 1}):
                damaged = changed(original, field, value)
                if json.dumps(damaged) == json.dumps(original):
                    continue
                path.write_text(json.dumps(damaged))
                settled = settle(tmp_path, job)
                assert settled.status == "invalid" or (field in notes and settled.status == "observed"), (
                    name, field, value, settled)
        for raw in ("{", "", "[]", "[" * 100000, "null"):
            path.write_text(raw)
            assert settle(tmp_path, job).status == "invalid", (name, raw[:9])
        path.write_text(json.dumps(original))
    assert settle(tmp_path, job).status == "observed"


@pytest.mark.parametrize("lost", ["job.json", "claim.json", "record.json", "record.json claim.json job.json"])
def test_lost_evidence_is_not_an_unused_or_disabled_check(tmp_path, monkeypatch, lost):
    """Without the job, cleanup finds the runtime again and selects by the pinned identity."""
    calls = tmp_path / "calls"
    docker = fake_docker(tmp_path, f"""
if "context" in sys.argv: raise SystemExit(print("unix:///run/test.sock"))
with open({str(calls)!r}, "a") as log: log.write(" ".join(sys.argv[1:]) + "\\n")
""")
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    job = make_job(tmp_path, docker=docker)
    write_job(tmp_path, job)
    write_record(tmp_path, job)
    for name in lost.split():
        (tmp_path / "check" / name).unlink()
    settled = settle(tmp_path, job)
    assert settled.status == "invalid" and "missing" in settled.reason
    assert "label=" + review_check.container_label(job) in calls.read_text()


def test_dispatch_pin_survives_the_wrapper_and_belongs_to_reviews(tmp_path):
    """The wrapper rewrites the marker when the engine starts."""
    pin, path = "c" * 64, tmp_path / "dispatch.json"
    wrapper = Path(review_check.__file__).parents[1] / "engine_wrapper.py"
    subprocess.run(
        [sys.executable, str(wrapper), "run", "--dispatch-id", "review-7-1", "--marker-path", str(path),
         "--result-path", str(tmp_path / "review.json"), "--envelope-path", str(tmp_path / "completion.json"),
         "--engine", "codex", "--stage", "review", "--pr-number", "7", "--deadline", str(time.time() + 60),
         "--base-ref", "main", "--base-sha", BASE, "--head-sha", HEAD, "--pre-label", "ai:implemented",
         "--review-check-sha256", pin, "--", "true"], capture_output=True, timeout=30)
    written = json.loads(path.read_text())
    assert written["review_check_sha256"] == pin and pipeline.valid_marker(written, expected_stage="review")
    for bad in ("", "C" * 64, "c" * 63, 7, None):
        assert not pipeline.valid_marker({**written, "review_check_sha256": bad})
    writer = {**written, "stage": "fix", "engine": "claude", "pre_label": "ai:changes-requested"}
    assert not pipeline.valid_marker(writer)


@pytest.mark.parametrize("cleanup_works", [True, False])
def test_interrupted_run_is_stopped_and_swept(tmp_path, monkeypatch, cleanup_works):
    """A killed runner leaves a claim. Its container must go before harvest continues."""
    calls = tmp_path / "calls"
    docker = fake_docker(tmp_path, f"""
import pathlib
with open({str(calls)!r}, "a") as log: log.write(" ".join(sys.argv[1:]) + "\\n")
removed = pathlib.Path({str(tmp_path / "removed")!r})
if "ps" in sys.argv and not removed.exists(): print("c0ffee")
if "rm" in sys.argv and {cleanup_works}: removed.touch()
""")
    job = make_job(tmp_path, docker=docker)
    write_job(tmp_path, job)
    runner = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        observe_child(monkeypatch, runner.pid)
        write_record(tmp_path, job, state="running", request=None, result=None, runner={
            "pid": runner.pid, "start_time": process_control.get_process_start_time(runner.pid)})
        settled = settle(tmp_path, job)
        assert runner.wait(timeout=5) != 0
    finally:
        runner.kill()
    assert settled.status == ("interrupted" if cleanup_works else "invalid")
    assert settled.clean is cleanup_works
    assert "label=" + review_check.container_label(job) in calls.read_text()


@pytest.mark.parametrize("state, started, outcome", [
    ("Z", 100.0, "gone"), ("S", 100.4, "live"), ("S", 500.0, "gone"), ("S", None, "unknown"),
])
def test_runner_identity_guards_the_kill(monkeypatch, state, started, outcome):
    monkeypatch.setattr(process_control, "get_process_state", lambda _: state)
    monkeypatch.setattr(process_control, "get_process_start_time", lambda _: started)
    monkeypatch.setattr(process_control, "pid_is_alive", lambda _: True)
    assert review_check._runner_state(4242, 100.0) == outcome


def test_cleanup_never_selects_another_repository_with_the_same_dispatch_id(tmp_path):
    job = make_job(tmp_path)
    assert review_check.container_label(job) != review_check.container_label({**job, "repo": "a/other"})


def test_safety_stop_survives_until_the_operator_clears_it(tmp_path):
    assert review_check.stopped(tmp_path) == ""
    review_check.stop(tmp_path, "container cleanup failed", "review-7-1")
    review_check.stop(tmp_path, "later reason", "review-7-2")
    assert review_check.stopped(tmp_path) == "container cleanup failed"
    (tmp_path / review_check.STOP_FILE).write_text("not json")
    assert review_check.stopped(tmp_path), "an unreadable stop record still stops the pilot"


# --- Runner decisions, without a container runtime ---


@pytest.mark.parametrize("exits, status, reason", [
    ([1, 0, 1, 0], "observed", ""),
    ([0, 0, 0, 0], "observed", ""),
    ([1, 0, 0, 0], "inconclusive", "flaky"),
    ([1, 0, 1, 1], "inconclusive", "flaky"),
    ([2, 0, 2, 0], "inconclusive", "exit status 2"),
    ([127], "inconclusive", "could not start"),
    ([126], "inconclusive", "could not start"),
])
def test_runner_reports_only_stable_expected_exits(repo, exits, status, reason):
    result, _ = run_with_exits(repo, exits)
    assert result["status"] == status and reason in result["reason"]
    if status == "observed":
        assert result["head"]["outcome"] == ("failed" if exits[0] else "passed")
        assert result["matches_expectation"] is (exits[0] == 1)


@pytest.mark.parametrize("output, status, reason", [
    (b"AssertionError: assert 1 == 6", "observed", ""),
    (b"ModuleNotFoundError: No module named 'dependency'", "inconclusive", "dependency"),
    (b"Error: Cannot find module 'left-pad'", "inconclusive", "dependency"),
    (b"error while loading shared libraries: libx.so.1: cannot open shared object file", "inconclusive", "dependency"),
])
def test_runner_separates_a_failed_test_from_a_missing_dependency(repo, output, status, reason):
    """The same exit status 1 can mean either."""
    result, _ = run_with_exits(repo, [1, 0, 1, 0], output=output)
    assert result["status"] == status and reason in result["reason"]


@pytest.mark.parametrize("sides, status", [("", "observed"), ("head", "inconclusive"), ("base", "inconclusive")])
def test_readiness_is_proved_in_each_source_copy(repo, sides, status):
    """An image can satisfy one revision only. The reviewer's test can also need a missing package."""
    test = "def test_x(): pass\n"
    result, runs = run_with_exits(repo, [1, 0, 1, 0], not_ready=sides, request=ask(command_id="probe", test_file=test))
    assert result["status"] == status, result
    if sides:
        assert f"not ready on the {sides}" in result["reason"] and runs == []
    assert {"head", "base"} >= {side for side, _ in run_with_exits.ready} >= {sides or "base"}
    assert all("tests/test_review_probe.py" in names for _, names in run_with_exits.ready)


def test_runner_shows_changes_to_the_test_and_its_configuration(repo):
    result, _ = run_with_exits(repo, [1, 0, 1, 0])
    assert result["changed_test_inputs"] == ["tests/test_total.py", "conftest.py"], "named files come first"
    assert result["changed_test_inputs_omitted"] == 0


@pytest.mark.parametrize("many, watch, status, first, omitted", [
    ("tests/t{:03}.py", ["*.lock"], "observed", "zconfig.lock", 5 + 3),
    ("tests/" + "x" * 200 + "{:03}.py", ["*.lock"], "observed", "zconfig.lock", None),   # bounded by size too
    ("w{:03}.lock", ["*.lock"], "inconclusive", "w000.lock", None),
])
def test_changed_input_list_never_hides_what_it_omits(repo, many, watch, status, first, omitted):
    """A full list must not push out a watched file or look complete."""
    repo.write({**{many.format(n): "new\n" for n in range(105)}, "zconfig.lock": "new\n"})
    repo.head = repo.commit("many changed inputs")
    result, runs = run_with_exits(repo, [0, 0, 0, 0], job=repo.job(
        watch=tuple(watch), commands={"unit": ("python", "tests")}))
    assert result["status"] == status, result
    shown = result["changed_test_inputs"]
    assert shown[0] == first and len(shown) <= 100 and sum(map(len, shown)) <= 8000
    assert result["changed_test_inputs_omitted"] > 0
    assert omitted is None or result["changed_test_inputs_omitted"] == omitted
    assert bool(runs) is (status == "observed"), "an unusable comparison runs no project code"


def test_changed_input_names_are_safe_to_send(repo):
    """A path that is not UTF-8 would make the reply unreadable for the reviewer's client."""
    if sys.platform == "darwin":
        pytest.skip("the filesystem refuses such a name")
    with open(os.path.join(os.fsencode(repo.path), b"tests/\xff\n.py"), "w") as stream:
        stream.write("new\n")
    repo.head = repo.commit("odd name")
    result, _ = run_with_exits(repo, [1, 0, 1, 0], job=repo.job(commands={"unit": ("python", "tests")}))
    unsafe = [ascii(name) for name in result["changed_test_inputs"] if not name.isprintable()]
    assert unsafe == [] and "tests/<ff><0a>.py" in result["changed_test_inputs"]


def test_runner_calls_a_command_missing_from_the_base_incomparable(repo):
    job = repo.job(commands={"unit": ("python", "tests/new.py::test_x")})
    result, runs = run_with_exits(repo, [0, 0, 0, 0], job=job)
    assert result["status"] == "inconclusive" and "both revisions" in result["reason"]
    assert runs == []


def test_runner_never_overwrites_a_submitted_file(repo):
    job = repo.job(test_path="tests/test_total.py")
    result, runs = run_with_exits(repo, [0, 0, 0, 0], job=job, request=ask(
        command_id="probe", test_file="def test_x(): pass\n"))
    assert result["status"] == "inconclusive" and "already exists" in result["reason"]
    assert runs == []


def test_source_copy_ignores_archive_rules_from_the_pull_request(repo):
    """`export-ignore` in the PR must not hide a file from its own check."""
    runner = review_check_runner.Runner(repo.job(), repo.path / "check")
    runner.start_clock()
    with runner.source(repo.head, ("tests/test_review_probe.py", b"probe")) as stream:
        names = {m.name: m for m in tarfile.open(fileobj=stream)}
    assert {"total.py", "hidden.py", "tests/test_total.py", "tests/test_review_probe.py"} <= set(names)
    assert names["run.sh"].mode & 0o111 and names["link"].issym()


def test_runner_invalidates_evidence_when_the_checkout_moves(repo):
    def edit(*_):
        (repo.path / "total.py").write_text("changed\n")
    result, _ = run_with_exits(repo, [1, 0, 1, 0], during=edit)
    assert result["status"] == "invalid" and "checkout" in result["reason"]


def test_runner_leaves_time_for_the_verdict(repo):
    job = repo.job()
    job["deadline"] = time.time() + review_check.RESERVE_SECONDS + 1
    result, runs = run_with_exits(repo, [1, 0, 1, 0], job=job)
    assert result["status"] == "inconclusive" and "time" in result["reason"]
    assert runs == []


@pytest.mark.parametrize("slow", ["rev-parse", "ls-tree", "create", "inspect"])
def test_project_code_never_starts_after_the_deadline(repo, monkeypatch, slow):
    """Preparation spends the same time limit as the command."""
    clock = Clock(monkeypatch, slow={slow: 310})
    result = clock.check(repo, repo.job(docker=fake_docker(repo.path.parent, FAKE_RUNTIME), seconds=300))
    assert result["status"] == "inconclusive" and "time limit" in result["reason"], result
    assert clock.started == []


@pytest.mark.parametrize("hung, pace", [
    *((name, 0) for name in ("rev-parse", "ls-tree", "cat-file", "create", "inspect", "rm", "ps")),
    ("", 14), ("", 28), ("", 59), ("ps", 14), ("rm", 28)])     # every command is slow
@pytest.mark.parametrize("left", [900, 200])
def test_slow_or_hung_commands_cannot_spend_the_report_time(repo, monkeypatch, hung, pace, left):
    """Cleanup has its own bound. Neither it nor preparation reaches the reserve."""
    clock = Clock(monkeypatch, hung=hung, pace=pace)
    job = repo.job(docker=fake_docker(repo.path.parent, FAKE_RUNTIME), seconds=300)
    job["deadline"] = clock.now + left
    result = clock.check(repo, job)
    spent = clock.now - clock.begin
    assert result["status"] in ("inconclusive", "invalid"), result
    assert spent <= 300 + review_check.CLEANUP_SECONDS, spent
    assert spent <= left - review_check.RESERVE_SECONDS, spent


def test_runner_always_reports_an_unexpected_failure(repo):
    """The reviewer waits for a reply. A lost one would spend its whole tool limit."""
    def fail(*_):
        raise KeyError("State")
    result, _ = run_with_exits(repo, [1, 0, 1, 0], during=fail)
    assert result["status"] == "inconclusive" and "KeyError" in result["reason"]


@pytest.mark.parametrize("path, value", [
    (("HostConfig", "NetworkMode"), "bridge"),
    (("HostConfig", "ReadonlyRootfs"), False),
    (("HostConfig", "Privileged"), True),
    (("HostConfig", "CapDrop"), []),
    (("HostConfig", "CapAdd"), ["SYS_ADMIN"]),
    (("HostConfig", "Binds"), ["/var/run/docker.sock:/var/run/docker.sock"]),
    (("HostConfig", "SecurityOpt"), []),
    (("HostConfig", "SecurityOpt"), ["no-new-privileges", "seccomp=unconfined"]),
    (("HostConfig", "Memory"), 0),
    (("HostConfig", "MemorySwap"), -1),
    (("HostConfig", "PidsLimit"), None),
    (("HostConfig", "PidMode"), "host"),
    (("HostConfig", "Init"), False),                # nothing would own orphaned descendants
    (("HostConfig", "Tmpfs"), {}),
    (("HostConfig", "Devices"), [{"PathOnHost": "/dev/sda"}]),
    (("Mounts",), [{"Type": "volume"}]),            # an image VOLUME is unbounded host storage
    (("Config", "User"), ""),
    (("Config", "Image"), "other"),
])
def test_container_that_differs_from_the_policy_never_starts(path, value):
    limits = policy()
    state = inspected(limits)
    assert review_check_runner.isolation_problem(state, limits) == ""
    target = state
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert review_check_runner.isolation_problem(state, limits)


STARTED = {"Status": "exited", "Running": False, "OOMKilled": False, "ExitCode": 0, "Error": "",
           "StartedAt": "2026-12-28T10:00:00Z", "FinishedAt": "2026-12-28T10:00:01Z"}
NEVER = "0001-01-01T00:00:00Z"


@pytest.mark.parametrize("client, state, code", [
    (0, {}, 0),
    (1, {"ExitCode": 1}, 1),                                                         # a genuine test failure
    (1, {"Status": "created", "StartedAt": NEVER, "FinishedAt": NEVER}, None),       # start refused, exit code 0
    (0, {"Status": "created", "StartedAt": NEVER, "FinishedAt": NEVER}, None),
    (1, {"Status": "created", "StartedAt": NEVER, "FinishedAt": NEVER, "ExitCode": 1, "Error": "no runtime"}, None),
    (1, {}, None),                                                                   # attachment lost, then a pass
    (-9, {"ExitCode": 1}, None),                                                     # client killed
    (1, {"Status": "running", "Running": True, "FinishedAt": NEVER}, None),
    (1, {"ExitCode": 1, "Error": "failed to copy input"}, None),
    (1, {"ExitCode": True}, None),
    (0, {"StartedAt": None}, None),
])
def test_only_a_completed_run_has_an_exit_status(repo, client, state, code):
    """A container that never started reports exit code zero."""
    docker = fake_docker(repo.path.parent, f"""
import json, os
if "create" in sys.argv: print("c0ffee")
if "start" in sys.argv:
    print("diagnostic", end="", flush=True)
    os.kill(os.getpid(), 9) if {client} < 0 else sys.exit({client})
if "inspect" in sys.argv:
    print({json.dumps([{**inspected(policy()), "State": {**STARTED, **state}}])!r})
""")
    runner = review_check_runner.Runner(repo.job(docker=docker), repo.path / "check")
    runner.start_clock()
    if code is not None:
        assert runner.container(garbage(), ["true"]) == (code, b"diagnostic")
        return
    with pytest.raises(review_check_runner.Inconclusive) as raised:
        runner.container(garbage(), ["true"])
    assert "did not complete" in str(raised.value) and raised.value.output == b"diagnostic"


def test_output_excerpt_is_bounded_and_free_of_control_text():
    raw = b"\x1b[31mred\x1b[0m\r\n" + b"x" * 5000 + b"\n" + b"line\n" * 500 + b"\xff<!-- pr-pipeline:review -->\x07"
    text = review_check_runner.excerpt(raw)
    assert len(text) <= review_check_runner.EXCERPT_CHARS
    assert "\x1b" not in text and "\x07" not in text and "<!--" not in text
    assert text.endswith("pr-pipeline:review -->")


# --- MCP exchange over the real server process ---


def test_server_allows_one_request_and_records_it_before_replying(repo):
    docker = fake_docker(repo.path.parent, FAKE_RUNTIME)
    job = repo.job(docker=docker)
    replies = serve(repo, job, [call(1), call(2)])
    first = json.loads(replies[1]["result"]["content"][0]["text"])
    assert first["status"] == "observed" and first["head"]["outcome"] == "failed"
    assert first["base"]["outcome"] == "passed" and first["matches_expectation"] is True
    assert "printed by" in first["untrusted_output"]["head"]
    assert replies[2]["result"]["isError"] is True
    settled = review_check.settle(repo.path / "check", repo.marker(), "a/b")
    assert settled.status == "observed", settled
    assert first["request_sha256"] == settled.record["result"]["request_sha256"]
    raw = (repo.path / "check" / review_check.RECORD).read_text()
    assert "printed by" not in raw, "project output stays out of retained and published evidence"


@pytest.mark.parametrize("lost", [None, "record.json", "claim.json"])
def test_server_refuses_a_request_after_a_restart(repo, lost):
    job = repo.job(docker=fake_docker(repo.path.parent, FAKE_RUNTIME))
    serve(repo, job, [call(1)])
    if lost:
        (repo.path / "check" / lost).unlink()
    replies = serve(repo, job, [call(1)])
    assert replies[1]["result"]["isError"] is True
    assert "one request" in replies[1]["result"]["content"][0]["text"]


def test_server_spends_the_request_on_a_refused_command(repo):
    docker = fake_docker(repo.path.parent, "raise SystemExit('no container for a refused request')")
    replies = serve(repo, repo.job(docker=docker), [call(1, command_id="rm"), call(2)])
    assert json.loads(replies[1]["result"]["content"][0]["text"])["status"] == "refused"
    assert replies[2]["result"]["isError"] is True
    assert review_check.settle(repo.path / "check", repo.marker(), "a/b").status == "refused"


def test_a_violation_that_cannot_be_recorded_still_stops_the_pilot(repo, monkeypatch):
    """A full disk must not turn invalid evidence into an interrupted run."""
    replies = []
    job = repo.job(docker=fake_docker(repo.path.parent, "raise SystemExit(1)"))
    server = review_check_runner.Server(job, repo.path / "check", lambda line: replies.append(json.loads(line)))
    monkeypatch.setattr(server.runner, "check", lambda request: ({"status": "invalid", "reason": "source changed"}, {}))
    monkeypatch.setattr(pipeline, "atomic_write", mock.Mock(side_effect=OSError("disk full")))
    monkeypatch.setattr(review_check, "_runner_state", lambda *_: "gone")   # the runner is this process
    server.handle(call(1))
    server.close()
    assert json.loads(replies[0]["result"]["content"][0]["text"])["status"] == "invalid"
    assert review_check.settle(repo.path / "check", repo.marker(), "a/b").status == "invalid"


def test_server_offers_nothing_but_the_check(repo):
    replies = serve(repo, repo.job(), [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "resources/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "shell", "arguments": {}}},
        ["not", "a", "request"],
    ])
    tools = replies[1]["result"]["tools"]
    assert [tool["name"] for tool in tools] == ["run_check"]
    assert tools[0]["inputSchema"]["properties"]["command_id"]["enum"] == ["probe", "unit"]
    assert replies[2]["error"] and replies[3]["error"]
    assert not (repo.path / "check" / review_check.RECORD).exists()


# --- Reviewer launch and harvest ---


@pytest.mark.parametrize("case, offered, logged", [
    ("off", False, None),
    ("on", True, "review_check_offered"),
    ("auto-approval", False, "review_check_skipped"),
    ("stopped", False, "review_check_skipped"),
    ("no-runtime", False, "review_check_skipped"),
])
def test_dispatch_offers_the_check_only_when_it_can_be_isolated(repo, tmp_path, monkeypatch, case, offered, logged):
    """Every other state launches the normal read-only review."""
    if case == "auto-approval":
        monkeypatch.setenv("PR_PIPELINE_REVIEW_AUTO_APPROVAL", "1")
    if case == "stopped":
        review_check.stop(tick.WT_ROOT, "container cleanup failed", "review-7-0")
    docker = tmp_path / "bin"
    docker.mkdir()
    fake_docker(docker, "raise SystemExit(1)" if case == "no-runtime" else "print('unix:///run/test.sock')")
    monkeypatch.setenv("PATH", f"{docker}:{os.environ['PATH']}")
    real, launched = subprocess.Popen, []

    def popen(argv, *args, **kwargs):
        if "codex" not in argv:
            return real(argv, *args, **kwargs)
        launched.append(argv)
        return mock.Mock(pid=12345)
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(tick, "_publish_marker_or_revert", lambda **kw: True)
    log = dispatch(repo, monkeypatch, None if case == "off" else policy())
    assert launched, [(e["action"], e["reason"]) for e in log]
    argv, = launched
    codex = argv[argv.index("codex"):]
    assert any("mcp_servers" in arg for arg in codex) is offered
    assert (review_check.TOOL in codex[-1]) is offered
    assert codex[codex.index("-s") + 1] == "read-only"
    job = Path(tick.WT_ROOT, "pr-7-scrub", review_check.DIRECTORY, review_check.JOB)
    assert job.exists() is offered
    pinned = json.loads(Path(tick.WT_ROOT, "pr-7/dispatch.json").read_text()).get("review_check_sha256")
    assert pinned == (review_check.digest(json.loads(job.read_text())) if offered else None)
    assert ("--review-check-sha256" in argv) is offered
    actions = [entry["action"] for entry in log if entry["action"].startswith("review_check")]
    assert actions == ([logged] if logged else [])


@pytest.mark.parametrize("damage, path, value, label", [
    (None, None, None, "ai:ready-for-human"),
    ("job.json", ("head_sha",), "BASE", "ai:needs-human-decision"),
    ("job.json", None, None, "ai:needs-human-decision"),                              # lost
    ("record.json", ("result", "head", "sha"), "BASE", "ai:needs-human-decision"),
    ("record.json", ("result", "head", "outcome"), "passed", "ai:needs-human-decision"),
    ("record.json", None, None, "ai:needs-human-decision"),                           # lost
])
def test_real_tick_offers_the_check_and_harvest_binds_its_evidence(report_repo, damage, path, value, label):
    """From the operator's config to the published comment. Codex, Docker and GitHub are doubles."""
    root, env = report_repo
    base, head = commit_defect(root, env)
    work = run_checked_review(root, env)
    report = json.loads((work / "pr-7/review.json").read_text())
    assert "head=failed base=passed" in report["verification"], "the reply must arrive before the verdict"
    if damage:
        damage_evidence(work, damage, path, base if value == "BASE" else value)
    run_report_tick(root, env)

    assert (root / "label").read_text() == label
    body, = json.loads((root / "reports.json").read_text())
    assert "printed by" not in body, "project output stays out of the published review"
    logged = check_log(work)
    assert set(logged) == {"review_check_offered", "review_check"}
    archived, = (work / ".harvest-evidence").glob("pr-7-*/review-check.json")
    record = json.loads(archived.read_text())
    assert record["status"] == logged["review_check"]["details"]["status"] == ("invalid" if damage else "observed")
    if damage:
        assert "evidence that is not valid" in body and "**Isolated check**" not in body
        assert review_check.stopped(work)
    else:
        assert "**Isolated check** `unit`: head failed, diff base passed" in body
        assert record["record"]["result"]["head"]["sha"] == head
        assert not review_check.stopped(work)


def test_real_tick_stops_the_pilot_when_the_reviewer_fails_after_a_violation(report_repo):
    """No report is harvested here. The next review must still run without the tool."""
    root, env = report_repo
    commit_defect(root, env)
    work = run_checked_review(root, env, codex=FAKE_CODEX + "raise SystemExit(9)\n")
    record = json.loads((work / "pr-7-scrub/review-check/record.json").read_text())
    damage_evidence(work, "record.json", ("result",), {
        **record["result"], "status": "invalid", "reason": "container cleanup failed"})
    run_report_tick(root, env)
    assert (root / "label").read_text() == "ai:needs-human-decision"
    assert "container cleanup failed" in review_check.stopped(work)
    archived, = (work / ".harvest-evidence").glob("pr-7-*/review-check.json")
    assert json.loads(archived.read_text())["status"] == "invalid"

    (root / "label").write_text("ai:implemented")
    run_report_tick(root, env)
    assert "container cleanup failed" in check_log(work)["review_check_skipped"]["reason"]


def test_harvest_waits_visibly_when_the_evidence_cannot_be_retained(repo):
    """An unused offer is still retained. A full disk must not hide why the review waits."""
    directory = Path(tick.WT_ROOT, "pr-7-scrub", review_check.DIRECTORY)
    directory.mkdir(parents=True)
    (directory / review_check.JOB).write_text(json.dumps(repo.job()))
    log = tick.TickLog(str(Path(tick.WT_ROOT, "tick.jsonl")))
    with mock.patch.object(tick, "TRUSTED_HEAD_REPO", "a/b"), \
            mock.patch.object(pipeline, "atomic_write", side_effect=OSError("disk full")):
        settled = tick._settle_review_check(
            7, str(Path(tick.WT_ROOT, "pr-7")), repo.marker(), "review-7-1", log)
    assert settled is None
    entry, = log.tail()
    assert entry["action"] == "archive_failed" and "retry" in entry["reason"]


def test_drift_discards_the_review_before_its_evidence_matters():
    """A moved head already requires a new review. Do not escalate the old one."""
    decide = dict(review="{}", comments="[]", trusted_author="me", report_protocol_version=2,
                  pinned_base="b", current_base="b", pinned_head="old", check_problem="stale evidence")
    assert pipeline.harvest_review(**decide, current_head="new")["action"] == "discard"
    kept = pipeline.harvest_review(**decide, current_head="old")
    assert kept["action"] == "escalate"


@pytest.mark.parametrize("evidence, reason", [
    ("unfinished", "could not be removed"),
    ("violation", "isolation differs"),
    ("contradiction", "does not follow"),
    ("lost-record", "missing"),
])
@pytest.mark.parametrize("exit_path", [
    "cleanup", "failed-review", "terminal", "killed", "markerless", "redispatch"])
def test_every_review_exit_stops_the_pilot_after_a_violation(tmp_path, monkeypatch, exit_path, evidence, reason):
    """Most of these exits never harvest a report. The next dispatch would offer the tool again."""
    wt_dir, check_dir = abandoned_check(tmp_path, evidence)
    monkeypatch.setattr(tick, "_converge_pipeline_labels", lambda *args, **kw: True)
    if exit_path == "cleanup":
        tick.cleanup_scratch(str(wt_dir))
    elif exit_path == "failed-review":
        assert tick._harvest_failed_reviewer(7, tick.WT_ROOT)
        archived, = Path(tick.WT_ROOT, ".harvest-evidence").glob("pr-7-*/review-check.json")
        assert json.loads(archived.read_text())["status"] == "invalid"
    elif exit_path == "terminal":
        assert tick._archive_and_cleanup_scratch(
            wt_root=tick.WT_ROOT, wt_dir=str(wt_dir), kind="pr", number=7, dispatch_id="review-7-1",
            tick_log=None, stage="review", phase="harvest", failure_reason="retained")
        archived, = Path(tick.WT_ROOT, ".harvest-evidence").glob("pr-7-*/review-check.json")
        assert json.loads(archived.read_text())["status"] == "invalid"
    elif exit_path == "killed":                 # the reviewer passed its deadline
        published = {**json.loads((wt_dir / "dispatch.json").read_text()), "engine": "codex", "stage": "review",
                     "deadline": 1.0, "base_ref": "main", "pre_label": "ai:implemented",
                     "pid": 99999, "start_time": 1000.0, "pgid": 99999}
        assert pipeline.valid_marker(published)
        (wt_dir / "dispatch.json").write_text(json.dumps(published))
        (wt_dir / "completion.json").unlink()
        assert reconcile(monkeypatch, wt_dir, "OPEN")["action"] == "kill_escalate"
    elif exit_path == "markerless":             # the PR merged, and Git can remove its worktree
        (wt_dir / "dispatch.json").unlink()
        monkeypatch.setattr(tick, "_remove_worktree", lambda path: shutil.rmtree(path) is None)
        assert reconcile(monkeypatch, wt_dir, "MERGED")["identity"] == "markerless"
    else:
        # The new lease has replaced the old marker by the time the check is offered.
        (wt_dir / "dispatch.json").write_text(json.dumps(marker(dispatch_id="review-7-2")))
        assert offer(wt_dir, policy()) == ((), "")
    assert reason in review_check.stopped(tick.WT_ROOT)
    assert check_dir.exists() is (evidence == "unfinished" or exit_path in ("failed-review", "killed"))


@pytest.mark.parametrize("evidence", ["unused", "observed", "refused"])
def test_an_abandoned_check_without_a_violation_leaves_the_pilot_running(tmp_path, evidence):
    wt_dir, check_dir = abandoned_check(tmp_path, evidence)
    tick.cleanup_scratch(str(wt_dir))
    assert not review_check.stopped(tick.WT_ROOT) and not check_dir.exists()


def test_cleanup_is_retried_until_no_container_remains(tmp_path):
    """The job is the only record of what to remove. The operator's clear must also hold."""
    wt_dir, check_dir = abandoned_check(tmp_path, "unfinished")
    tick.cleanup_scratch(str(wt_dir))
    assert not wt_dir.exists() and (check_dir / review_check.JOB).exists()
    assert os.listdir(check_dir.parent) == [review_check.DIRECTORY], "nothing else is retained"
    fake_docker(tmp_path, "")                       # the operator repaired Docker ...
    Path(tick.WT_ROOT, review_check.STOP_FILE).unlink()     # ... and cleared the stop
    tick.cleanup_scratch(str(wt_dir))
    assert not check_dir.parent.exists()
    assert not review_check.stopped(tick.WT_ROOT), "settled evidence must not stop the pilot twice"


def test_evidence_is_kept_while_the_stop_cannot_be_recorded(tmp_path, monkeypatch, capsys):
    wt_dir, check_dir = abandoned_check(tmp_path, "violation")
    with monkeypatch.context() as broken:
        broken.setattr(review_check, "stop", mock.Mock(side_effect=OSError("disk full")))
        tick.cleanup_scratch(str(wt_dir))
        assert "disk full" in capsys.readouterr().err
        wt_dir.mkdir()
        assert offer(wt_dir, policy()) == ((), ""), "an unsettled violation cannot offer the tool again"
    assert (check_dir / review_check.RECORD).exists()
    offer(wt_dir, None)
    assert "isolation differs" in review_check.stopped(tick.WT_ROOT) and not check_dir.exists()


# --- Preflight ---


@pytest.mark.parametrize("case, code, paid, text", [
    ("off", 0, False, ""),
    ("outside-target", 0, False, "SKIP"),
    ("malformed", 1, False, "review_check image"),
    ("no-runtime", 1, False, "docker"),
    ("not-ready", 1, False, "not ready"),
    ("working", 0, True, "PASS(d)"),
    ("tool-cancelled", 1, True, "did not reach"),
])
def test_preflight_proves_one_exchange_before_the_pilot_is_used(tmp_path, monkeypatch, case, code, paid, text):
    target = tmp_path / "target"
    target.mkdir()
    if case != "outside-target":
        subprocess.run(["git", "init", "-q", str(target)], check=True)
        subprocess.run(["git", "-C", str(target), "remote", "add", "origin", "https://github.com/a/b.git"], check=True)
        (target / "total.py").write_text("return sum(values[1:])" if case == "not-ready" else "return sum(values)")
        subprocess.run(["git", "-C", str(target), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(target), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "commit", "-qm", "target"], check=True)
    image = "latest" if case == "malformed" else IMAGE
    config = tmp_path / "config.toml"
    config.write_text('[operator]\nlogin = "me"\n' + ("" if case == "off" else (
        f'[repos."a/b".review_check]\nenabled = true\nimage = "{image}"\nready = ["load-project"]\n'
        '[repos."a/b".review_check.commands]\nunit = ["true"]\n')))
    (tmp_path / "auth.json").write_text("{}")
    fake_docker(tmp_path, "raise SystemExit(1)" if case == "no-runtime" else FAKE_CONTEXT)
    codex = tmp_path / "codex"
    body = FAKE_CODEX
    if case == "tool-cancelled":
        body = """import json, pathlib, sys
args = sys.argv[1:]
pathlib.Path(args[args.index("-o") + 1]).write_text(json.dumps({"report_protocol_version": 2,
    "verdict": "needs_human_decision", "findings": [], "reasoning": "The tool was cancelled.", "scope": "s",
    "verification": "none", "risks": "", "observations": ""}))
"""
    codex.write_text(f"#!{sys.executable}\nopen({str(tmp_path / 'paid')!r}, 'w').close()\n{body}")
    codex.chmod(0o755)
    for name in ("PIPELINE_REPO", "DOCKER_HOST"):
        monkeypatch.delenv(name, raising=False)
    result = subprocess.run(
        [sys.executable, str(Path(review_check.__file__).with_name("review_check_probe.py")), str(codex)],
        cwd=target, capture_output=True, text=True, timeout=60,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "CODEX_HOME": str(tmp_path),
             "PR_PIPELINE_CONFIG": str(config), "HOME": str(tmp_path)})
    assert result.returncode == code, result.stdout + result.stderr
    assert (tmp_path / "paid").exists() is paid
    assert text in result.stdout + result.stderr


# --- Real isolation ---


def test_container_denies_host_network_and_writes(repo, image, monkeypatch):
    """Harmless canaries stand in for credentials, sockets and submitted source."""
    monkeypatch.setenv("OPENAI_API_KEY", "harmless-canary")
    canary = repo.path.parent / "host-canary"
    canary.write_text("host only")
    probe = f"""
import os, pathlib, socket
def denied(action):
    try: action()
    except OSError: return
    raise SystemExit(1)
denied(lambda: pathlib.Path({str(canary)!r}).read_text())
denied(lambda: pathlib.Path({str(repo.path / "total.py")!r}).read_text())
denied(lambda: pathlib.Path({str(Path.home())!r}).iterdir().__next__())
denied(lambda: pathlib.Path("/var/run/docker.sock").stat())
denied(lambda: pathlib.Path("/etc/review-check").write_text("x"))
denied(lambda: pathlib.Path("/usr/review-check").write_text("x"))
denied(lambda: socket.create_connection(("1.1.1.1", 53), timeout=2))
denied(lambda: socket.getaddrinfo("example.com", 80))
denied(lambda: os.setuid(0))
assert "OPENAI_API_KEY" not in os.environ and "harmless-canary" not in os.environ.values()
pathlib.Path("total.py").write_text("scratch only")
"""
    result = real_run(repo, image, probe)
    assert result["status"] == "observed", result
    assert result["head"]["outcome"] == result["base"]["outcome"] == "passed", result
    assert "values[1:]" in (repo.path / "total.py").read_text()


def test_setup_failure_in_a_container_is_not_a_test_result(repo, image):
    """Some `tar` programs exit 1, the usual status of a failed test."""
    runner = review_check_runner.Runner(repo.job(image=image, ready=("true",)), repo.path / "check")
    runner.start_clock()
    code, _ = runner.container(garbage(), ["true"])
    assert code == 126 and code not in range(1, 126), "no operator can declare this status a test failure"


@pytest.mark.parametrize("loads, status", [("total", "observed"), ("missing_dependency", "inconclusive")])
def test_container_reports_a_head_that_needs_a_missing_package(repo, image, loads, status):
    """The head alone imports the package, so only the readiness of each copy can show it."""
    repo.write({"needs.py": f"import {loads}\n"})
    repo.head = repo.commit("needs")
    result = real_run(repo, image, "import os, sys\nsys.exit(os.path.exists('needs.py'))\n",
                      ready=("python", "-c", "import os\nif os.path.exists('needs.py'): import needs"))
    assert result["status"] == status, result
    if status == "inconclusive":
        assert "not ready on the head" in result["reason"]
    else:
        assert (result["head"]["outcome"], result["base"]["outcome"]) == ("failed", "passed")


def test_container_attributes_a_defect_to_the_head(repo, image):
    result = real_run(repo, image, "from total import total\nraise SystemExit(total([5, 1]) != 6)\n")
    assert (result["head"]["outcome"], result["base"]["outcome"]) == ("failed", "passed"), result
    assert result["matches_expectation"] is True


@pytest.mark.parametrize("probe, limits, reason", [
    ("import time; time.sleep(60)", {"seconds": 10}, "time limit"),
    ("x = bytearray(400 * 2**20); print(len(x))", {"memory_mb": 64}, "memory limit"),
    ("open('/tmp/big', 'wb').write(b'x' * 64 * 2**20)", {"storage_mb": 16}, "storage"),
    ("import os\nfor _ in range(200): os.fork() or __import__('time').sleep(5)", {"processes": 16}, "process"),
    ("while True: print('x' * 65536)", {}, "output limit"),
    ("import subprocess; subprocess.Popen(['sleep', '300'], start_new_session=True)", {}, ""),
])
def test_container_limits_end_the_check_and_every_descendant(repo, image, probe, limits, reason):
    started = time.monotonic()
    result = real_run(repo, image, probe, **limits)
    assert result["status"] == ("inconclusive" if reason else "observed"), result
    assert reason in result["reason"], result
    assert time.monotonic() - started < 45


def test_container_is_removed_when_the_reviewer_disappears(repo, image):
    """Codex death closes stdin. That is the only signal a killed review sends."""
    job = repo.job(image=image, commands={"probe": ("python", "{test}")}, ready=("true",))
    proc = start_server(repo, job)
    send(proc, INITIALIZE, call(1, command_id="probe", test_file="import time; time.sleep(60)"))
    wait_for(lambda: containers(job, "status=running"))
    proc.stdin.close()
    assert proc.wait(timeout=30) == 0
    assert not containers(job)
    record = json.loads((repo.path / "check" / review_check.RECORD).read_text())
    assert record["result"]["status"] == "inconclusive" and "cancelled" in record["result"]["reason"]


def test_settlement_removes_the_container_of_a_killed_runner(repo, image):
    job = repo.job(image=image, commands={"probe": ("python", "{test}")}, ready=("true",))
    proc = start_server(repo, job)
    send(proc, INITIALIZE, call(1, command_id="probe", test_file="import time; time.sleep(60)"))
    wait_for(lambda: containers(job, "status=running"))
    proc.kill()
    proc.wait(timeout=5)
    assert containers(job), "a killed runner cannot clean up after itself"
    assert review_check.settle(repo.path / "check", repo.marker(), "a/b").status == "interrupted"
    assert not containers(job)


# --- Helpers ---


def policy_table(**changes):
    return {"enabled": True, "image": IMAGE, "ready": ["true"], "test_path": "tests/test_review_probe.py",
            "watch": ["conftest.py"], "commands": {
                "unit": ["python", "tests/test_total.py"],
                "probe": ["python", "-m", "pytest", "{test}"]}, **changes}


def policy(**changes):
    parsed, problem = review_check.parse_policy(policy_table())
    assert not problem
    return parsed._replace(**changes)


def ask(**changes):
    return {"command_id": "unit", "question": "Does total skip the first value?",
            "expected_head": "failed", "expected_base": "passed", **changes}


def marker(**changes):
    return {"dispatch_id": "review-7-1", "pr_number": 7, "head_sha": HEAD, "base_sha": BASE, **changes}


def enable_check(env, name):
    """Add the shared test policy to the operator's config for one repository."""
    table = policy_table()
    commands = table.pop("commands")
    lines = [f'[repos."{name}".review_check]', *(f"{key}={json.dumps(value)}" for key, value in table.items()),
             f'[repos."{name}".review_check.commands]', *(f"{key}={json.dumps(value)}" for key, value in commands.items())]
    with open(env["PR_PIPELINE_CONFIG"], "a") as config:
        config.write("\n".join(lines) + "\n")


def commit_defect(root, env):
    """Give the offline PR a base that sums correctly and a head that does not."""
    revisions = []
    for body in ("sum(values)", "sum(values[1:])"):
        (root / "total.py").write_text(f"def total(values):\n    return {body}\n")
        for args in (["add", "total.py"], ["commit", "-qm", body]):
            subprocess.run([env["LOOP_TEST_GIT"], *args], cwd=root, check=True)
        revisions.append(subprocess.check_output(
            [env["LOOP_TEST_GIT"], "rev-parse", "HEAD"], cwd=root, text=True).strip())
    base, head = revisions
    subprocess.run([env["LOOP_TEST_GIT"], "update-ref", "refs/remotes/origin/main", base], cwd=root, check=True)
    env["LOOP_TEST_SHA"] = head
    return base, head


def make_job(tmp_path, *, docker="docker", **changes):
    return review_check.make_job(
        policy(**changes), marker={**marker(), "deadline": time.time() + 3600}, repo="a/b",
        worktree=str(tmp_path), docker=docker, host="")


def fields(value, path=()):
    """List every field of a JSON object, including the objects that hold others."""
    for key, child in value.items() if isinstance(value, dict) else ():
        yield (*path, key)
        yield from fields(child, (*path, key))


def changed(record, path, value):
    """Return a copy with exactly one field replaced."""
    copy = json.loads(json.dumps(record))
    target = copy
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return copy


def garbage():
    stream = tempfile.TemporaryFile()
    stream.write(b"not an archive" * 100)
    stream.seek(0)
    return stream


def write_job(tmp_path, job):
    directory = tmp_path / "check"
    directory.mkdir(exist_ok=True)
    (directory / review_check.JOB).write_text(json.dumps(job))


def write_record(tmp_path, job, **changes):
    """Write what the runner retains for one finished check, and its separate claim."""
    argv = list(job["policy"]["commands"]["unit"])
    claim = {"job_sha256": review_check.digest(job), "dispatch_id": job["dispatch_id"],
             "runner": changes.pop("runner", {"pid": 2**22 + 1, "start_time": 1.0})}
    request = {**ask(), "test_sha256": ""}
    record = {**claim, "state": "finished", "request": request, "result": {
        "status": "observed", "reason": "", "argv": argv, "image": job["policy"]["image"],
        "environment_sha256": review_check.environment_digest(job, argv),
        "request_sha256": review_check.digest(request),
        "changed_test_inputs": ["conftest.py"], "changed_test_inputs_omitted": 0, "seconds": 1.5,
        "head": {"sha": job["head_sha"], "exits": [1, 1], "outcome": "failed"},
        "base": {"sha": job["base_sha"], "exits": [0, 0], "outcome": "passed"},
        "matches_expectation": True}, **changes}
    (tmp_path / "check" / "claim.json").write_text(json.dumps(claim))
    (tmp_path / "check" / review_check.RECORD).write_text(json.dumps(record))
    return record


def settle(tmp_path, job):
    """Settle against the marker that dispatch pinned to this job."""
    return review_check.settle(tmp_path / "check", marker(review_check_sha256=review_check.digest(job)), "a/b")


def abandoned_check(tmp_path, evidence):
    """Leave one review's checkout and check state as a review that will not be harvested."""
    wt_dir = Path(tick.WT_ROOT, "pr-7")
    check_dir = Path(tick.WT_ROOT, "pr-7-scrub", review_check.DIRECTORY)
    wt_dir.mkdir()
    check_dir.mkdir(parents=True)
    (check_dir.parent / "tmp").mkdir()
    (check_dir.parent / "auth.json").symlink_to(tmp_path / "login")
    job = make_job(tmp_path, docker=fake_docker(
        tmp_path, "if 'ps' in sys.argv: print('c0ffee')" if evidence == "unfinished" else ""))
    (tmp_path / "check").symlink_to(check_dir)
    write_job(tmp_path, job)
    if evidence != "unused":
        record = write_record(tmp_path, job)
    if evidence == "unfinished":
        write_record(tmp_path, job, state="running", request=None, result=None)
    if evidence == "refused":
        write_record(tmp_path, job, request={}, result={"status": "refused", "reason": "Unknown command ID."})
    if evidence == "violation":
        write_record(tmp_path, job, result={
            **record["result"], "status": "invalid", "reason": "The container isolation differs from the policy."})
    if evidence == "contradiction":
        (check_dir / review_check.RECORD).write_text(json.dumps(changed(record, ("result", "head", "sha"), BASE)))
    if evidence == "lost-record":
        (check_dir / review_check.RECORD).unlink()
    (wt_dir / "dispatch.json").write_text(json.dumps(marker(review_check_sha256=review_check.digest(job))))
    (wt_dir / "completion.json").write_text("{}")
    return wt_dir, check_dir


def reconcile(monkeypatch, wt_dir, state):
    """Reconcile PR 7 for the review stage. GitHub and the reviewer process are replaced."""
    monkeypatch.setattr(tick, "gh_text", lambda *args: state)
    monkeypatch.setattr(tick, "gh_json", lambda *args: {"state": state, "labels": [{"name": "ai:reviewing"}]})
    live = process_control.get_process_start_time
    monkeypatch.setattr(process_control, "get_process_start_time", lambda pid: 1000.0 if pid == 99999 else live(pid))
    monkeypatch.setattr(process_control, "terminate_process_group", lambda *args, **kw: True)
    return tick._reconcile_one(7, str(wt_dir), tick._REVIEWER_CONFIG, None)


def offer(wt_dir, check_policy):
    """Prepare the check for a new dispatch of the same PR."""
    return tick._offer_review_check(
        check_policy, wt_dir=str(wt_dir), marker=marker(dispatch_id="review-7-2", deadline=time.time() + 3600),
        auto_approval=False, tick_log=None)


def run_checked_review(root, env, codex=None):
    """Dispatch one real reviewer that uses the check, and wait for it to finish."""
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    fake_docker(bin_dir, FAKE_CONTEXT)
    (bin_dir / "codex").write_text(f"#!{sys.executable}\n{codex or FAKE_CODEX}")
    enable_check(env, "example/loop")
    (root / "label").write_text("ai:implemented")
    work = root / ".claude/worktrees"
    run_report_tick(root, env)
    wait_for((work / "pr-7/completion.json").exists)
    return work


def damage_evidence(work, name, path, value):
    """Change one field of a retained file, or lose the file when no field is given."""
    target = work / "pr-7-scrub" / review_check.DIRECTORY / name
    if path is None:
        target.unlink()
    else:
        target.write_text(json.dumps(changed(json.loads(target.read_text()), path, value)))


def check_log(work):
    entries = [json.loads(line) for path in (work / ".tick-log").glob("*.jsonl")
               for line in path.read_text().splitlines()]
    return {e["action"]: e for e in entries if e["action"].startswith("review_check")}


def observe_child(monkeypatch, child):
    """Let this test read its own child. The suite hides every other process."""
    platform = "linux" if sys.platform == "linux" else "bsd"
    start = getattr(process_control, f"_{platform}_start_time")
    state = getattr(process_control, f"_{platform}_process_state")
    monkeypatch.setattr(process_control, "get_process_start_time",
                        lambda pid: start(pid) if pid in (child, os.getpid()) else None)
    monkeypatch.setattr(process_control, "get_process_state", lambda pid: state(pid) if pid == child else None)


def fake_docker(directory, body):
    path = Path(directory) / "docker"
    path.write_text(f"#!{sys.executable} -IS\nimport sys\n{body}")
    path.chmod(0o755)
    return str(path)


def inspected(limits, exit_code=0):
    """The `docker inspect` view of a correctly isolated container."""
    size = limits.memory_mb * 2**20
    return {
        "Mounts": [], "Config": {"User": "65534:65534", "Image": limits.image},
        "State": {**STARTED, "ExitCode": exit_code},
        "HostConfig": {
            "NetworkMode": "none", "ReadonlyRootfs": True, "Privileged": False, "CapDrop": ["ALL"],
            "CapAdd": None, "Binds": None, "SecurityOpt": ["no-new-privileges"], "Memory": size,
            "MemorySwap": size, "PidsLimit": limits.processes, "PidMode": "", "IpcMode": "private", "Init": True,
            "Devices": [], "Tmpfs": {"/tmp": review_check_runner.scratch_options(limits)},
        },
    }


# Models create, inspect, start and removal closely enough to drive the server.
# The exit status depends on the copied source, as a real check does.
FAKE_RUNTIME = '''
import json, pathlib, tarfile
state = pathlib.Path(__file__).with_suffix(".state")
args = sys.argv[1:]
if "create" in args:
    # Only a project that the image cannot load fails its readiness command.
    ready = {"true": "ready", "exit 0": "ready", "load-project": "0"}.get(args[-1], "0")
    state.write_text(ready); print("c0ffee")
elif "inspect" in args:
    code, view = state.read_text(), json.loads(%r)
    view["State"]["ExitCode"] = 0 if code == "ready" else int(code)
    print(json.dumps([view]))
elif "start" in args:
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
        source = {m.name: archive.extractfile(m).read() for m in archive if m.isfile()}
    defect = b"values[1:]" in source.get("total.py", b"") or ("check.sh" in source and "base-only" not in source)
    print("printed by the project")
    if state.read_text() != "ready":
        state.write_text(str(int(defect)))
        raise SystemExit(int(defect))
elif "ps" in args and state.exists():
    print("c0ffee")
elif "rm" in args:
    state.unlink(missing_ok=True)
''' % json.dumps(inspected(policy()))


# The same runtime for callers that also resolve the daemon and image first.
FAKE_CONTEXT = FAKE_RUNTIME.replace("args = sys.argv[1:]", """args = sys.argv[1:]
if "context" in args or "image" in args: raise SystemExit(print("unix:///run/test.sock"))""")


class Repo:
    """A base that sums correctly and a head that skips the first value."""

    def __init__(self, path):
        self.path, self.pin = path, {}
        (path / "tests").mkdir(parents=True)
        self.git("init", "-q")
        self.write({"total.py": "def total(values):\n    return sum(values)\n",
                    "tests/test_total.py": "old\n", "conftest.py": "old\n", "notes.md": "old\n"})
        self.base = self.commit("base")
        (path / "run.sh").write_text("#!/bin/sh\n")
        (path / "run.sh").chmod(0o755)
        (path / "link").symlink_to("total.py")
        self.write({"total.py": "def total(values):\n    return sum(values[1:])\n",
                    "tests/test_total.py": "new\n", "conftest.py": "new\n", "notes.md": "new\n",
                    "tests/new.py": "new\n", "hidden.py": "x = 1\n", ".gitattributes": "hidden.py export-ignore\n"})
        self.head = self.commit("head")

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                              cwd=self.path, check=True, capture_output=True, text=True).stdout.strip()

    def write(self, files):
        for name, text in files.items():
            (self.path / name).write_text(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def marker(self, **changes):
        return marker(head_sha=self.head, base_sha=self.base, **changes, **self.pin)

    def job(self, *, docker=None, **changes):
        job = review_check.make_job(
            policy(**changes), marker={**self.marker(), "deadline": time.time() + 3600}, repo="a/b",
            worktree=str(self.path), docker=docker or shutil.which("docker") or "docker",
            host=os.environ.get("DOCKER_HOST", ""))
        # The controller keeps this directory beside the checkout. Git ignores it here.
        directory = self.path / "check"
        directory.mkdir(exist_ok=True)
        (directory / review_check.JOB).write_text(json.dumps(job))
        self.pin = {"review_check_sha256": review_check.digest(job)}
        return job


def run_with_exits(repo, exits, *, job=None, request=None, during=None, output=b"output", not_ready=""):
    """Drive the decision logic with chosen exit statuses in run order."""
    job = job or repo.job()
    runner = review_check_runner.Runner(job, repo.path / "check")
    parsed, problem = review_check.validate_request(runner.policy, request or ask())
    assert not problem
    remaining, runs = list(exits), []
    run_with_exits.ready = []

    def container(stream, argv, *_):
        with tarfile.open(fileobj=stream) as archive:
            names = archive.getnames()
        if argv == list(runner.policy.ready):
            side = "head" if "hidden.py" in names else "base"
            run_with_exits.ready.append((side, names))
            return int(side == not_ready), output
        runs.append(argv)
        if during:
            during()
        return remaining.pop(0), output
    with mock.patch.object(runner, "container", side_effect=container), \
            mock.patch.object(review_check, "sweep", return_value=""):
        result, _ = runner.check(parsed)
    return result, runs


class Clock:
    """Simulated time for the runner. A slow command advances it once and still completes.

    With ``pace``, every command takes that long. A hung command, or one that
    is slower than its limit, spends the whole limit and is stopped.
    """

    def __init__(self, monkeypatch, *, slow=None, hung="", pace=0):
        self.now = self.begin = 1_000_000.0
        slow = dict(slow or {})
        self.started, real, popen = [], subprocess.run, subprocess.Popen

        def run(argv, **kwargs):
            if (hung and hung in argv) or pace > kwargs["timeout"]:
                self.now += kwargs["timeout"]
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            for word in [word for word in slow if word in argv]:
                self.now += slow.pop(word)
            self.now += pace
            return real(argv, **kwargs)

        def start(argv, *args, **kwargs):
            if "start" in argv:
                self.started.append(argv)
            return popen(argv, *args, **kwargs)
        times = SimpleNamespace(monotonic=lambda: self.now, time=lambda: self.now, sleep=time.sleep)
        processes = SimpleNamespace(**{name: getattr(subprocess, name) for name in (
            "DEVNULL", "PIPE", "STDOUT", "SubprocessError", "TimeoutExpired", "CalledProcessError")},
            run=run, Popen=start)
        for module in (review_check, review_check_runner):
            monkeypatch.setattr(module, "time", times)
            monkeypatch.setattr(module, "subprocess", processes)

    def check(self, repo, job):
        if job["deadline"] > self.begin + 10**6:
            job["deadline"] = self.begin + 3600
        runner = review_check_runner.Runner(job, repo.path / "check")
        request, problem = review_check.validate_request(runner.policy, ask())
        assert not problem
        return runner.check(request)[0]


def real_run(repo, image, probe, ready=("python", "-c", "pass"), **limits):
    job = repo.job(image=image, ready=ready, commands={"probe": ("python", "{test}")},
                   test_path="review_probe.py", **limits)
    runner = review_check_runner.Runner(job, repo.path / "check")
    request, problem = review_check.validate_request(
        runner.policy, ask(command_id="probe", test_file=probe))
    assert not problem
    try:
        result, output = runner.check(request)
    finally:
        assert not containers(job)
    return {**result, "output": output}


def containers(job, *filters):
    args = ["docker", "ps", "-aq", "--filter", "label=" + review_check.container_label(job)]
    for value in filters:
        args += ["--filter", value]
    return subprocess.run(args, capture_output=True, text=True, check=True).stdout.split()


def dispatch(repo, monkeypatch, check_policy):
    """Launch one review from the target checkout with GitHub and fetch replaced."""
    repo.git("update-ref", "refs/remotes/origin/main", repo.base)
    monkeypatch.chdir(repo.path)
    monkeypatch.setattr(tick, "TARGET_REMOTE", "origin")
    monkeypatch.setattr(tick, "TRUSTED_HEAD_REPO", "a/b")
    monkeypatch.setattr(tick, "TRUSTED_REVIEW_AUTHOR", "me")
    monkeypatch.setattr(tick, "_fetch", lambda *args: None)
    monkeypatch.setattr(tick, "relabel", lambda *args: None)
    monkeypatch.setattr(tick, "gh_text", lambda *args: "main" if "baseRefName" in args else repo.head)
    # test_launch_discussion covers real acquisition. This test starts after it.
    monkeypatch.setattr(tick, "_read_pr_discussion", lambda *args, **kw: (
        {"pr": {"title": "Sum values", "body": "Closes #1"}}, []))
    monkeypatch.setattr(pipeline, "touches_review_policy", lambda *args: False)
    log = tick.TickLog(str(Path(tick.WT_ROOT, "tick.jsonl")))
    tick._dispatch_one_reviewer(pr_number=7, pre_label="ai:implemented", tick_log=log,
                                review_model="m", review_effort="low", check_policy=check_policy)
    return log.tail()


# Starts the MCP server exactly as the launch flags describe it, as Codex does.
# The offline loop puts a git double first on PATH. The runner needs the real one.
FAKE_CODEX = f"GIT = {os.path.dirname(shutil.which('git'))!r}" + """
import json, os, pathlib, subprocess, sys, tomllib
args, server = sys.argv[1:], {}
if args == ["--version"]:
    raise SystemExit(print("codex-cli 0.142.5"))
for value in (args[i + 1] for i, arg in enumerate(args) if arg == "-c"):
    if value.startswith("mcp_servers.review_check."):
        server.update(tomllib.loads("value." + value.partition("review_check.")[2])["value"])
proc = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, text=True,
                        env={**os.environ, "PATH": GIT + os.pathsep + os.environ["PATH"]})
def ask(number, method, **params):
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}) + "\\n")
    proc.stdin.flush()
    return json.loads(proc.stdout.readline())["result"]
ask(0, "initialize", protocolVersion="2025-06-18")
tool, = ask(1, "tools/list")["tools"]
assert [tool["name"]] == server["enabled_tools"]
reply = json.loads(ask(2, "tools/call", name=tool["name"], arguments={
    "command_id": tool["inputSchema"]["properties"]["command_id"]["enum"][-1], "question": "Is the first value lost?",
    "expected_head": "failed", "expected_base": "passed"})["content"][0]["text"])
proc.stdin.close()
proc.wait()
pathlib.Path(args[args.index("-o") + 1]).write_text(json.dumps({
    "report_protocol_version": 2, "verdict": "ready_for_human", "findings": [], "reasoning": "r", "scope": "s",
    "verification": f"head={reply['head']['outcome']} base={reply['base']['outcome']} {reply['environment_sha256']}",
    "risks": "", "observations": ""}))
"""


INITIALIZE = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}


def call(number, **changes):
    return {"jsonrpc": "2.0", "id": number, "method": "tools/call",
            "params": {"name": "run_check", "arguments": ask(**changes)}}


def start_server(repo, job):
    return subprocess.Popen(
        [sys.executable, "-I", review_check_runner.__file__, str(repo.path / "check")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=repo.path,
        env={"PATH": os.environ["PATH"], "HOME": str(repo.path.parent)})


def send(proc, *messages):
    for message in messages:
        proc.stdin.write(json.dumps(message) + "\n")
    proc.stdin.flush()


def serve(repo, job, messages):
    """Exchange each message in turn and return replies by request id."""
    proc = start_server(repo, job)
    timer = threading.Timer(30, proc.kill)
    timer.start()
    replies = {}
    try:
        for message in [INITIALIZE, *messages]:
            send(proc, message)
            if isinstance(message, dict):
                reply = json.loads(proc.stdout.readline())
                replies[reply["id"]] = reply
        proc.stdin.close()
        assert proc.wait(timeout=20) == 0
    finally:
        timer.cancel()
        proc.kill()
    return replies


def wait_for(condition, seconds=20):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "condition not reached"
        time.sleep(0.1)
