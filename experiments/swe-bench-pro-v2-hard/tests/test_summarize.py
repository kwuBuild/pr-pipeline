"""Offline checks for the results ledger, on synthetic Harbor job directories."""

import csv
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "summarize.py"
TASKS = ["instance_a", "instance_b", "instance_c"]
TWICE = {"agent_timeout_multiplier": 2.0}  # 5,940 seconds for the agents of this folder


@pytest.fixture
def jobs(tmp_path):
    (tmp_path / "ids.txt").write_text("\n".join(TASKS) + "\n")
    return tmp_path


def test_score_comes_from_the_replay_not_the_agent_sandbox(jobs):
    trial(jobs, "t-A-r1", "instance_a", reward=1)
    trial(jobs, "t-A-r1-regrade", "instance_a", reward=0)
    row = ledger(jobs)[0]
    assert (row["outcome"], row["agent_sandbox_reward"]) == ("unresolved", "1")
    assert (row["workflow"], row["repeat"], row["trial_id"]) == ("A", "1", "id-t-A-r1-instance_a")


def test_absent_trials_and_absent_scores_stay_visible(jobs):
    trial(jobs, "t-A-r1", "instance_a", reward=1)
    assert [row["outcome"] for row in ledger(jobs)] == ["ungraded", "missing", "missing"]


def test_failed_runs_count_in_cost_per_resolution(jobs):
    for task, reward, cost in zip(TASKS, (1, 0, 0), (2.0, 3.0, 4.0)):
        trial(jobs, "t-A-r1", task, cost=cost)
        trial(jobs, "t-A-r1-regrade", task, reward=reward)
    out = summarize(jobs)
    assert "resolved 1/3" in out and "cost $9.00" in out and "$9.00 per resolution" in out


def test_unknown_cost_is_a_lower_bound(jobs):
    for task, cost in zip(TASKS, (2.0, None, 4.0)):
        trial(jobs, "t-A-r1", task, cost=cost)
        trial(jobs, "t-A-r1-regrade", task, reward=1)
    out = summarize(jobs)
    assert "cost >= $6.00 (1 trial unknown)" in out and ">= $2.00 per resolution" in out


@pytest.mark.parametrize("change, flag", [
    ({"error": ("NonZeroAgentExitCodeError", "Command failed (exit 124): x")}, "timeout"),
    ({"error": ("AgentTimeoutError", "late")}, "timeout"),
    ({"error": ("ApiRateLimitError", "Command failed (exit 1): x")}, "error:ApiRateLimitError"),
    ({"patch": ""}, "empty_patch"),
    ({"patch": None}, "missing_patch"),
    ({"log": '{"type": "turn.failed"}\n'}, "turn_not_completed"),
    ({"sessions": 2}, "extra_sessions"),
])
def test_suspect_agent_trials_are_flagged(jobs, change, flag):
    trial(jobs, "t-A-r1", "instance_a", **change)
    trial(jobs, "t-A-r1-regrade", "instance_a", reward=0)
    assert flag in ledger(jobs)[0]["flags"].split(";")


def test_clean_trial_has_no_flags(jobs):
    trial(jobs, "t-A-r1", "instance_a")
    trial(jobs, "t-A-r1-regrade", "instance_a", reward=1)
    assert ledger(jobs)[0]["flags"] == ""


@pytest.mark.parametrize("replayed", [{"apply_rc": 1}, {"patch": None}, None])
def test_a_score_without_the_patch_is_no_score(jobs, replayed):
    """The replay then scored the original repository."""
    trial(jobs, "t-A-r1", "instance_a", cost=2.0)
    trial(jobs, "t-A-r1-regrade", "instance_a", reward=0, replayed=replayed)
    row = ledger(jobs)[0]
    assert (row["outcome"], row["flags"], row["cost_usd"]) == ("ungraded", "patch_not_applied", "2.0")


@pytest.mark.parametrize("patch", ["diff", ""])
def test_a_score_for_another_answer_is_no_score(jobs, patch):
    complete(jobs, instance_a={"patch": patch}, replayed={"patch": "jobs/t-A-r1/instance_a__1/agent/model.patch"})
    row = next(row for row in ledger(jobs) if (row["workflow"], row["task_id"]) == ("B", "instance_a"))
    assert row["outcome"] == "ungraded" and "wrong_patch" in row["flags"]
    assert "B vs A: not compared" in summarize(jobs)


OWN = "t-B-r1/instance_a__1/agent/model.patch"


@pytest.mark.parametrize("patch", ["diff", ""])
@pytest.mark.parametrize("source", [
    f"/archive/jobs/{OWN}", f"../archive/jobs/{OWN}", f"archive/{OWN}",  # the same names in another folder
    "jobs/t-B-r1/instance_a__1/agent/../workflow/1-implement/model.patch"])
def test_a_patch_with_the_same_name_elsewhere_is_not_this_answer(jobs, source, patch):
    complete(jobs, instance_a={"patch": patch}, replayed={"patch": source})
    row = place(jobs, "B", "instance_a")
    assert row["outcome"] == "ungraded" and "wrong_patch" in row["flags"].split(";")
    assert "B vs A: not compared" in summarize(jobs)


def test_a_relative_source_needs_a_known_starting_folder(jobs):
    trial(jobs, "t-B-r1", "instance_a")
    trial(jobs, "t-B-r1-regrade", "instance_a", reward=1, settings={"trials_dir": str(jobs / "jobs/t-B-r1-regrade")})
    assert ledger(jobs)[0]["outcome"] == "ungraded" and "wrong_patch" in ledger(jobs)[0]["flags"].split(";")


@pytest.mark.parametrize("form", ["relative", "absolute", "moved", "linked"])
def test_the_trials_own_patch_is_recognized_however_it_is_named(jobs, form):
    source = str(jobs / "jobs" / OWN) if form == "absolute" else f"./jobs/../jobs/{OWN}"
    workflow(trial(jobs, "t-B-r1", "instance_a"))
    trial(jobs, "t-B-r1-regrade", "instance_a", reward=1, replayed={"patch": source})
    if form in ("moved", "linked"):  # the whole folder, after the replay
        (jobs / "jobs").rename(jobs / "kept")
    if form == "linked":
        (jobs / "jobs").symlink_to(jobs / "kept")
    if form == "moved":
        (jobs / "new").mkdir()
        (jobs / "kept").rename(jobs / "new/jobs")
        (jobs / "ids.txt").rename(jobs / "new/ids.txt")
    assert (row := ledger(jobs / "new" if form == "moved" else jobs)[0])["outcome"] == "resolved" and not row["flags"]


@pytest.mark.parametrize("patch", ["diff", ""])
@pytest.mark.parametrize("code", [1, None])
def test_a_failed_application_is_no_score_even_for_an_empty_patch(jobs, patch, code):
    trial(jobs, "t-B-r1", "instance_a", patch=patch)
    trial(jobs, "t-B-r1-regrade", "instance_a", reward=1, replayed={"apply_rc": code})
    assert ledger(jobs)[0]["outcome"] == "ungraded" and "patch_not_applied" in ledger(jobs)[0]["flags"].split(";")


@pytest.mark.parametrize("extra", [("t-B-r01", "1"), ("t-B-r1", "2")])
def test_two_trials_for_one_place_keep_their_cost_but_have_no_score(jobs, extra):
    complete(jobs)
    trial(jobs, extra[0], "instance_a", suffix=extra[1], cost=5.0)
    out = summarize(jobs)
    assert [row["outcome"] for row in ledger(jobs) if (row["workflow"], row["task_id"]) == ("B", "instance_a")] == ["ungraded"] * 2
    assert "B vs A: not compared" in out and "duplicate_trial" in out and "cost $11.00" in out


def test_two_replays_of_one_answer_are_no_score(jobs):
    complete(jobs)
    trial(jobs, "t-B-r1-regrade", "instance_a", suffix="2", reward=0)
    assert "instance_a ungraded duplicate_replay" in summarize(jobs)


@pytest.mark.parametrize("record, flag", [
    ({"stages": [{"stage": "1-implement", "completed": True}, {"stage": "3-fix", "completed": False}]}, "failed:3-fix"),
    ({"outcome": "controller_exit_3"}, "controller_exit_3"), ({"outcome": "error"}, "error"),
    ({"workflow": "C", "stages": [{"stage": "1-implement", "completed": True}]}, "no_review"),
    ({"unsupported_calls": 2}, "unsupported_calls"), ({"not_saved": ["tick-log: x"]}, "not_saved")])
def test_a_failure_inside_the_pipeline_is_shown_even_if_the_answer_is_right(jobs, record, flag):
    path = trial(jobs, "t-C-r1", "instance_a")
    (path / "workflow").mkdir()
    (path / "workflow/workflow.json").write_text(json.dumps({"outcome": "needs-human-decision"} | record))
    trial(jobs, "t-C-r1-regrade", "instance_a", reward=1)
    row = ledger(jobs)[0]
    assert (row["outcome"], row["flags"]) == ("resolved", flag)
    assert f"to check: C r1 instance_a {flag}" in summarize(jobs)


def test_a_deadline_excuses_only_the_stage_that_it_interrupted(jobs):
    path = trial(jobs, "t-C-r1", "instance_a", error=("NonZeroAgentExitCodeError", "Command failed (exit 124): x"))
    workflow(path, outcome="timeout", stages=[
        {"stage": "1-implement", "completed": False, "interrupted": False}, {"stage": "2-implement", "completed": True},
        {"stage": "3-review", "completed": False}, {"stage": "4-review", "completed": False, "interrupted": True}])
    assert ledger(jobs)[0]["flags"] == "timeout;failed:1-implement;failed:3-review"


@pytest.mark.parametrize("name, flags", [("A", ""), ("B", "missing_record"), ("C", "missing_record")])
def test_a_lost_record_is_not_a_clean_run(jobs, name, flags):
    """Without it, nobody can see a crash inside the pipeline. The official runner has no such record."""
    trial(jobs, f"t-{name}-r1", "instance_a")
    trial(jobs, f"t-{name}-r1-regrade", "instance_a", reward=1)
    assert (ledger(jobs)[0]["outcome"], ledger(jobs)[0]["flags"]) == ("resolved", flags)


def test_a_lost_patch_is_no_score_but_an_empty_one_is(jobs):
    for task, patch in zip(TASKS, (None, "")):
        trial(jobs, "t-A-r1", task, patch=patch)
        trial(jobs, "t-A-r1-regrade", task, reward=0, replayed={"patch": None})
    assert [(row["outcome"], row["flags"]) for row in ledger(jobs)[:2]] == [
        ("ungraded", "missing_patch"), ("unresolved", "empty_patch")]


def test_workflow_b_stage_logs_are_read(jobs):
    path = trial(jobs, "t-B-r1", "instance_a", log=None, sessions=0)
    for stage in ("1-implement", "2-review"):
        (path / "workflow" / stage / "sessions").mkdir(parents=True)
        (path / "workflow" / stage / "sessions/s.jsonl").write_text("{}\n")
        (path / "workflow" / stage / "codex.txt").write_text('{"type": "turn.completed"}\n')
    (path / "workflow/workflow.json").write_text(json.dumps({"outcome": "approved"}))
    trial(jobs, "t-B-r1-regrade", "instance_a", reward=1)
    row = ledger(jobs)[0]
    assert (row["flags"], row["workflow_outcome"]) == ("", "approved")


@pytest.mark.parametrize("ending", ["ready-for-human", "max-iterations", "needs-human-decision", "timeout"])
def test_the_replay_decides_however_the_pipeline_ended(jobs, ending):
    """An answer without the reviewer's approval counts, whether it is right or wrong."""
    for task, reward in zip(TASKS, (1, 0)):
        path = trial(jobs, "t-C-r1", task)
        (path / "workflow").mkdir()
        (path / "workflow/workflow.json").write_text(json.dumps({"outcome": ending}))
        trial(jobs, "t-C-r1-regrade", task, reward=reward)
    assert [(row["outcome"], row["workflow_outcome"]) for row in ledger(jobs)[:2]] == [
        ("resolved", ending), ("unresolved", ending)]


def test_pairs_compare_the_same_task_and_repeat(jobs):
    complete(jobs)
    out = summarize(jobs)
    assert "B vs A: 3 pairs, both 1, only B 1, only A 0, neither 1" in out
    assert "mean cost difference $+1.00" in out and "McNemar" in out


def test_an_empty_patch_and_a_timeout_can_be_compared(jobs):
    complete(jobs, instance_c={"patch": "", "error": ("AgentTimeoutError", "late")}, replayed={"patch": None})
    assert "B vs A: 3 pairs" in summarize(jobs)


@pytest.mark.parametrize("lost, reason", [
    ("t-B-r1/instance_c__1", "missing"), ("t-B-r1-regrade/instance_c__1", "ungraded"),
    ("t-A-r1/instance_c__1", "missing"), ("t-A-r1-regrade", "ungraded"),
    ("t-B-r1/instance_c__1/agent/model.patch", "ungraded missing_patch"),
    ("t-B-r1-regrade/instance_c__1/agent/replay.json", "ungraded patch_not_applied")])
def test_an_incomplete_comparison_is_refused_but_its_cost_is_shown(jobs, lost, reason):
    complete(jobs)
    path = jobs / "jobs" / lost
    shutil.rmtree(path) if path.is_dir() else path.unlink()
    out = summarize(jobs)
    assert "B vs A: not compared" in out and f"{lost[2]} r1 instance_c {reason}" in out
    assert "pairs" not in out and "McNemar" not in out and "difference" not in out
    assert "A: resolved" in out and "B: resolved" in out and "cost $" in out


def test_a_longer_limit_is_stated_and_its_time_is_measured(jobs):
    for task, minutes in zip(TASKS, (30, 70, 90)):
        path = trial(jobs, "t-C-r1", task, minutes=minutes, settings=TWICE)
        workflow(path, budget_sec=5940, stages=[
            {"stage": "1-implement", "completed": True, "wall_sec": 1200.0}, {"stage": "2-review", "completed": True, "wall_sec": 90.5},
            {"stage": "3-fix", "completed": True, "wall_sec": 600.0}, {"stage": "4-review", "completed": True, "wall_sec": 30.0}])
        trial(jobs, "t-C-r1-regrade", task, reward=1)
    out, row = summarize(jobs), ledger(jobs)[0]
    assert (row["time_limit_sec"], row["stage_sec"]) == ("5940", "1-implement 1200.0; 2-review 90.5; 3-fix 600.0; 4-review 30.0")
    assert "TIME LIMIT 99 min, not the official 49 min. Do not compare these scores with published ones." in out
    assert "2 of 3 trials needed more time than the official limit" in out
    assert "median stage: implement 20.0 min, review 1.0 min, fix 10.0 min" in out


def test_the_official_limit_needs_no_warning(jobs):
    trial(jobs, "t-A-r1", "instance_a")
    workflow(trial(jobs, "t-C-r1", "instance_a"), budget_sec=2940)
    assert [row["time_limit_sec"] for row in ledger(jobs) if row["task_id"] == "instance_a"] == ["2940", "2940"]
    assert "TIME LIMIT" not in summarize(jobs)


def test_workflows_with_different_limits_are_not_compared(jobs):
    complete(jobs, settings=TWICE)  # A ignores this
    for path in (jobs / "jobs/t-B-r1").iterdir():
        workflow(path, budget_sec=5940)
    out = summarize(jobs)
    assert "B vs A: not compared" in out and "different time limits" in out and "McNemar" not in out


@pytest.mark.parametrize("settings, seconds", [
    (TWICE, "5940"), ({"timeout_multiplier": 2.0}, "5940"),
    ({"timeout_multiplier": 3.0, "agent_timeout_multiplier": 1.0}, "2940"), ({}, "2940"),
    ({"agent": {"override_timeout_sec": 600}}, "600"), ({"agent": {"max_timeout_sec": 600}}, "600")])
@pytest.mark.parametrize("record", [None, "without its limit"])
def test_a_lost_record_does_not_hide_the_limit(jobs, settings, seconds, record):
    """An interrupted export loses workflow.json, but Harbor has kept the settings of the trial."""
    complete(jobs, settings=settings)
    if record is None:
        for path in (jobs / "jobs/t-B-r1").iterdir():
            (path / "workflow/workflow.json").unlink()
    assert place(jobs, "B", "instance_a")["time_limit_sec"] == seconds
    out = summarize(jobs)
    assert ("TIME LIMIT" in out) == (seconds != "2940")


def test_the_official_runner_keeps_its_limit(jobs):
    """Harbor's multiplier can only shorten it."""
    for task, factor in zip(TASKS, (2.0, 1.0, 0.5)):
        trial(jobs, "t-A-r1", task, settings={"agent_timeout_multiplier": factor})
    assert [row["time_limit_sec"] for row in ledger(jobs)] == ["2940", "2940", "1500"]


def test_a_longer_trial_without_its_record_is_not_compared_with_the_official_one(jobs):
    complete(jobs, settings=TWICE)
    out = summarize(jobs)
    assert (place(jobs, "A", "instance_a")["time_limit_sec"], place(jobs, "B", "instance_a")["time_limit_sec"]) == ("2940", "5940")
    assert "B vs A: not compared" in out and "different time limits" in out and "McNemar" not in out


@pytest.mark.parametrize("settings, budget", [({}, 5940), (TWICE, 2940), (None, None)])
def test_a_limit_without_proof_is_unknown_and_not_compared(jobs, settings, budget):
    complete(jobs, workflows="AB")
    complete_as(jobs, "C", settings, budget)
    out = summarize(jobs)
    row = place(jobs, "C", "instance_a")
    assert (row["outcome"], row["cost_usd"], row["time_limit_sec"]) == ("resolved", "1.0", "")
    assert "unknown_limit" in row["flags"].split(";")
    assert "C vs A: not compared" in out and "C r1 instance_a unknown time limit" in out
    assert "TIME LIMIT unknown for 3 of 3 trials" in out
    assert "B vs A: 3 pairs" in out and "C: resolved 3/3" in out and "cost $3.00" in out


def test_two_unknown_limits_are_not_equal(jobs):
    for name in "CD":
        complete_as(jobs, name, None, None)
    assert "D vs C: not compared" in summarize(jobs)


def test_the_agents_own_record_is_enough_without_harbors_settings(jobs):
    complete_as(jobs, "C", None, 2940)
    assert (place(jobs, "C", "instance_a")["time_limit_sec"], place(jobs, "C", "instance_a")["flags"]) == ("2940", "no_review")


def test_workflows_with_different_repeats_are_not_compared(jobs):
    complete(jobs)
    complete(jobs, repeat=2, workflows="A")
    out = summarize(jobs)
    assert "B vs A: not compared" in out and "different repeats" in out and "McNemar" not in out


# --- Helpers ---


def complete(jobs, repeat=1, workflows="AB", replayed=None, settings={}, **changes):
    """Every trial and every score, for three tasks. The record of B does not mention a limit."""
    for name, rewards in (("A", (1, 0, 0)), ("B", (1, 1, 0))):
        for task, reward in zip(TASKS, rewards) if name in workflows else ():
            job, change = f"t-{name}-r{repeat}", changes.get(task, {})
            path = trial(jobs, job, task, cost=2.0 if name == "B" else 1.0, settings=settings, **change)
            if name == "B":
                workflow(path)
            trial(jobs, f"{job}-regrade", task, reward=reward, replayed=replayed if change and replayed else ...)


def complete_as(jobs, name, settings, budget):
    """Three solved trials of one workflow. ``None`` leaves out Harbor's settings or the agent's limit."""
    for task in TASKS:
        path = trial(jobs, f"t-{name}-r1", task, settings=settings or {})
        if settings is None:
            result = json.loads((path / "result.json").read_text())
            (path / "result.json").write_text(json.dumps(result | {"config": None}))
        workflow(path, workflow="C", **({"budget_sec": budget} if budget else {}))
        trial(jobs, f"t-{name}-r1-regrade", task, reward=1)


def place(jobs, name, task):
    return next(row for row in ledger(jobs) if (row["workflow"], row["task_id"]) == (name, task))


def workflow(path, **record):
    (path / "workflow").mkdir(exist_ok=True)
    (path / "workflow/workflow.json").write_text(json.dumps({"outcome": "ready-for-human", "stages": []} | record))


def trial(jobs, job, task, *, suffix="1", reward=None, cost=1.0, error=None, patch="diff", replayed=..., minutes=10,
          log='{"type": "turn.completed"}\n', sessions=1, settings={}):
    path = jobs / "jobs" / job / f"{task}__{suffix}"
    (path / "agent/sessions").mkdir(parents=True)
    for n in range(sessions):
        (path / f"agent/sessions/{n}.jsonl").write_text("{}\n")
    if log is not None:
        (path / "agent/codex.txt").write_text(log)
    if patch is not None:
        (path / "agent/model.patch").write_text(patch)
    if job.endswith("-regrade") and replayed is not None:
        source = f"jobs/{job.removesuffix('-regrade')}/{task}__{suffix}/agent/model.patch"
        (path / "agent/replay.json").write_text(json.dumps(
            {"patch": source, "apply_rc": 0} | ({} if replayed is ... else replayed)))
    config = {"trials_dir": f"jobs/{job}", "timeout_multiplier": 1.0, "agent_timeout_multiplier": None} | settings
    (path / "result.json").write_text(json.dumps({
        "id": f"id-{job}-{task}", "task_name": f"swebench-pro/{task}", "trial_name": path.name, "config": config,
        "agent_result": {"cost_usd": cost, "n_input_tokens": 10, "n_cache_tokens": 4, "n_output_tokens": 2},
        "agent_execution": {"started_at": "2026-01-01T00:00:00Z", "finished_at": f"2026-01-01T{minutes // 60:02}:{minutes % 60:02}:00Z"},
        "exception_info": error and {"exception_type": error[0], "exception_message": error[1]},
        "verifier_result": None if reward is None else {"rewards": {"reward": reward}}}))
    return path


def command(jobs):
    return [sys.executable, str(SCRIPT), "--jobs", str(jobs / "jobs"), "--prefix", "t",
            "--ids", str(jobs / "ids.txt"), "--csv", str(jobs / "out.csv")]


def summarize(jobs):
    return subprocess.run(command(jobs), capture_output=True, text=True, check=True).stdout


def ledger(jobs):
    summarize(jobs)
    with (jobs / "out.csv").open(newline="") as rows:
        return list(csv.DictReader(rows))
