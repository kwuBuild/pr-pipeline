#!/usr/bin/env python3
"""Join agent jobs with their official replay jobs into one ledger.

Reads Harbor job directories named ``<prefix>-<WORKFLOW>-r<N>`` and
``<prefix>-<WORKFLOW>-r<N>-regrade``. The replay supplies the score. The agent
job supplies cost, time and failures. Standard library only; it grades nothing.
"""

from __future__ import annotations

import argparse
import collections
import csv
import itertools
import json
import math
import os
import re
import statistics
import sys
from datetime import datetime
from pathlib import Path

from time_limit import OFFICIAL_AGENT_SEC, OFFICIAL_SEC, harbor_limit, own_limit

FIELDS = ["task_id", "workflow", "repeat", "outcome", "flags", "cost_usd", "agent_wall_sec", "workflow_outcome",
          "time_limit_sec", "stage_sec", "input_tokens", "cached_input_tokens", "output_tokens", "agent_sandbox_reward", "patch_bytes",
          "trial_id", "trial_name", "agent_job", "replay_trial_id", "replay_job"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--jobs", type=Path, required=True, help="Harbor jobs directory")
    parser.add_argument("--prefix", required=True, help="job name before -<WORKFLOW>-r<N>")
    parser.add_argument("--ids", type=Path, required=True, help="file with the expected task ids")
    parser.add_argument("--csv", type=Path, required=True, help="ledger to write")
    args = parser.parse_args()

    tasks = list(dict.fromkeys(args.ids.read_text().split()))
    runs = sorted((m[1], int(m[2]), path) for path in args.jobs.iterdir()
                  if (m := re.fullmatch(re.escape(args.prefix) + r"-([A-Z])-r(\d+)", path.name)))
    if not runs:
        sys.exit(f"no {args.prefix}-<WORKFLOW>-r<N> jobs in {args.jobs}")
    rows = []
    for (workflow, repeat), group in itertools.groupby(runs, key=lambda run: run[:2]):
        jobs = [(job, load(job), load(job.with_name(job.name + "-regrade"))) for _, _, job in group]
        for task in tasks:
            found = [make_row(task, workflow, repeat, job.name, agent, replays[task])
                     for job, agents, replays in jobs for agent in agents[task]]
            if len(found) > 1:  # keep the costs, but do not choose one of the scores
                for row in found:
                    row |= {"outcome": "ungraded", "flags": f"{row['flags']};duplicate_trial".strip(";")}
            rows += found or [make_row(task, workflow, repeat, jobs[0][0].name, None, [])]
    with args.csv.open("w", newline="") as out:
        writer = csv.DictWriter(out, FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    report(rows)


def load(job: Path) -> dict[str, list[tuple[Path, dict]]]:
    trials = collections.defaultdict(list)
    for path in sorted(job.glob("*/result.json")):
        result = json.loads(path.read_text())
        trials[result["task_name"].split("/")[-1]].append((path.parent, result))
    return trials


def make_row(task, workflow, repeat, job, agent, replays) -> dict:
    row = dict.fromkeys(FIELDS) | {"task_id": task, "workflow": workflow, "repeat": repeat, "agent_job": job,
                                   "outcome": "missing", "flags": ""}
    if agent is None:
        return row
    path, result = agent
    usage, timing = result.get("agent_result") or {}, result.get("agent_execution") or {}
    row |= {"trial_id": result["id"], "trial_name": result["trial_name"], "cost_usd": usage.get("cost_usd"),
            "input_tokens": usage.get("n_input_tokens"), "cached_input_tokens": usage.get("n_cache_tokens"),
            "output_tokens": usage.get("n_output_tokens"), "agent_sandbox_reward": reward(result)}
    if timing.get("started_at") and timing.get("finished_at"):
        start, end = (datetime.fromisoformat(timing[k]) for k in ("started_at", "finished_at"))
        row["agent_wall_sec"] = round((end - start).total_seconds(), 1)

    flags = []
    if error := result.get("exception_info"):
        timed_out = error["exception_type"] == "AgentTimeoutError" or "(exit 124)" in error["exception_message"]
        flags.append("timeout" if timed_out else "error:" + error["exception_type"])
    patch = path / "agent/model.patch"
    if patch.exists():
        row["patch_bytes"] = patch.stat().st_size
    if not row["patch_bytes"]:  # no change is an answer, but a lost patch is not
        flags.append("empty_patch" if patch.exists() else "missing_patch")
    # One log per Codex session: agent/ for A, workflow/<stage>/ for B.
    logs = [path / "agent/codex.txt", *sorted(path.glob("workflow/*/codex.txt"))]
    logs = [log for log in logs if log.exists()]
    if not logs or any('"turn.completed"' not in log.read_text(errors="replace") for log in logs):
        flags.append("turn_not_completed")
    # Harbor prices only the newest session file in A, so extra files mean missing cost.
    if len(list(path.glob("agent/sessions/**/*.jsonl"))) > 1:
        flags.append("extra_sessions")
    record = path / "workflow/workflow.json"
    inside = json.loads(record.read_text()) if record.exists() else {}
    row["time_limit_sec"] = time_limit(workflow, harbor_settings(path, result), inside.get("budget_sec"))
    if row["time_limit_sec"] is None:
        flags.append("unknown_limit")
    if inside:
        row["workflow_outcome"] = inside["outcome"]
        row["stage_sec"] = "; ".join(f"{stage['stage']} {stage['wall_sec']}" for stage in inside.get("stages", []) if "wall_sec" in stage)
        # A failure inside the pipeline needs a look, even if the answer is right or the time ran out later.
        # Only the stage that the deadline interrupted has not failed. The agent marks it.
        flags += [f"failed:{stage['stage']}" for stage in inside.get("stages", [])
                  if not stage.get("completed", True) and not stage.get("interrupted")]
        if re.match("controller_exit|error", inside["outcome"]):
            flags.append(inside["outcome"])
        if inside.get("workflow") == "C" and not any(stage["stage"].endswith("review") for stage in inside["stages"]):
            flags.append("no_review")
        flags += [name for name in ("unsupported_calls", "not_saved") if inside.get(name)]
    elif workflow != "A":  # then nobody can see a failure inside
        flags.append("missing_record")

    row["outcome"] = "ungraded"
    if len(replays) > 1:
        flags.append("duplicate_replay")
    elif replays:
        [(replay_path, result)] = replays
        row |= {"replay_trial_id": result["id"], "replay_job": replay_path.parent.name}
        record = replay_path / "agent/replay.json"
        replayed = json.loads(record.read_text()) if record.exists() else {}
        # The replay names the patch it used. For an empty or missing patch, it names none and applies nothing.
        used, code = replayed.get("patch"), replayed.get("apply_rc")
        applied = code == 0 if used else not code and not row["patch_bytes"]
        if used and not same_patch(used, patch, replay_path, harbor_settings(replay_path, result)):
            flags.append("wrong_patch")
        elif not record.exists() or not applied:
            flags.append("patch_not_applied")
        elif patch.exists() and (score := reward(result)) is not None:
            row["outcome"] = "resolved" if score >= 1 else "unresolved"
    row["flags"] = ";".join(flags)
    return row


def harbor_settings(path: Path, result: dict) -> dict | None:
    """The settings of a trial. Harbor writes them to a file of their own first, and later to the result."""
    own = path / "config.json"
    return json.loads(own.read_text()) if own.exists() else result.get("config")


def time_limit(workflow: str, settings: dict | None, recorded: int | None) -> int | None:
    """The seconds that the agent had, or None if the trial's files do not prove them.

    ``recorded`` is what the agent of B or C noted in workflow.json. An
    interrupted export can lose it, but Harbor's settings give the same value.
    """
    if workflow == "A":  # the official runner ignores the multiplier, so only Harbor can stop it earlier
        return int(min(OFFICIAL_AGENT_SEC, harbor_limit(settings or {})))
    if settings is None:
        return recorded
    if recorded not in (None, own_limit(settings)):
        return None
    return int(min(own_limit(settings), harbor_limit(settings)))


def same_patch(used: str, patch: Path, replay: Path, settings: dict | None) -> bool:
    """Whether a replay's record names this very file, and not one with the same name in another folder."""
    source, job = Path(used), (settings or {}).get("trials_dir")
    if not source.is_absolute():
        # Harbor wrote both paths from one working directory, so the way from the replay's job to the patch is known.
        if not job or Path(job).is_absolute():
            return False
        source = replay.parent / os.path.relpath(source, job)
    return source.resolve() == patch.resolve()


def reward(result: dict):
    return ((result.get("verifier_result") or {}).get("rewards") or {}).get("reward")


def report(rows: list[dict]) -> None:
    repeats = {row["repeat"] for row in rows}
    for workflow, group in itertools.groupby(rows, key=lambda row: row["workflow"]):
        group = list(group)
        ran = [row for row in group if row["outcome"] != "missing"]
        count = {name: sum(row["outcome"] == name for row in group) for name in
                 ("resolved", "unresolved", "ungraded", "missing")}
        costs = [row["cost_usd"] for row in ran if row["cost_usd"] is not None]
        unknown = len(ran) - len(costs)
        bound = ">= " if unknown else ""
        note = f" ({unknown} trial{'s' * (unknown > 1)} unknown)" if unknown else ""
        each = f"{bound}${sum(costs) / count['resolved']:.2f} per resolution" if count["resolved"] else "no resolution"
        walls = [row["agent_wall_sec"] for row in ran if row["agent_wall_sec"] is not None]
        print(f"{workflow}: resolved {count['resolved']}/{count['resolved'] + count['unresolved']} graded, "
              f"{count['ungraded']} ungraded, {count['missing']} missing, "
              f"{sum('timeout' in row['flags'].split(';') for row in group)} timeouts")
        print(f"   cost {bound}${sum(costs):.2f}{note}, {each}")
        if walls:
            print(f"   agent wall time median {statistics.median(walls) / 60:.1f} min, total {sum(walls) / 3600:.1f} h")
        stages = collections.defaultdict(list)
        for name, seconds in re.findall(r"\d+-(\w+) ([\d.]+)", " ".join(row["stage_sec"] or "" for row in ran)):
            stages[name].append(float(seconds) / 60)
        if stages:
            print("   median stage: " + ", ".join(f"{name} {statistics.median(times):.1f} min" for name, times in stages.items()))
        if unproven := sum(row["time_limit_sec"] is None for row in ran):
            print(f"   TIME LIMIT unknown for {unproven} of {len(ran)} trials. Do not compare their scores.")
        if limits(ran) - {OFFICIAL_AGENT_SEC}:
            longest = " and ".join(f"{limit / 60:.0f}" for limit in sorted(limits(ran)))
            print(f"   TIME LIMIT {longest} min, not the official {OFFICIAL_AGENT_SEC / 60:.0f} min. "
                  "Do not compare these scores with published ones.")
            print(f"   {sum(wall > OFFICIAL_SEC for wall in walls)} of {len(ran)} trials needed more time than the official limit")
        for row in group:
            if row["flags"]:
                print(f"   to check: {workflow} r{row['repeat']} {row['task_id']} {row['flags']}")

    cells = {(row["workflow"], row["task_id"], row["repeat"]): row for row in rows}
    for base, other in itertools.combinations(sorted({row["workflow"] for row in rows}), 2):
        # Comparing only what is left would favor the workflow that lost its difficult tasks.
        both = [row for row in rows if row["workflow"] in (base, other)]
        gaps = [f"{row['workflow']} r{row['repeat']} {row['task_id']} {row['outcome']} {row['flags']}".strip()
                for row in both if row["outcome"] not in ("resolved", "unresolved")]
        if len({frozenset(row["repeat"] for row in both if row["workflow"] == name) for name in (base, other)}) > 1:
            gaps.append(f"{base} and {other} have different repeats")
        gaps += [f"{row['workflow']} r{row['repeat']} {row['task_id']} unknown time limit"
                 for row in both if row["outcome"] != "missing" and row["time_limit_sec"] is None]
        if len(limits(both)) > 1:
            gaps.append(f"{base} and {other} have different time limits")
        if gaps:
            print(f"{other} vs {base}: not compared, because the results do not match:")
            print("\n".join(f"   {gap}" for gap in gaps))
            continue
        pairs = [(row, cells[other, *key[1:]]) for key, row in cells.items() if key[0] == base]
        won = [(x["outcome"] == "resolved", y["outcome"] == "resolved") for x, y in pairs]
        gained, lost = won.count((False, True)), won.count((True, False))
        print(f"{other} vs {base}: {len(pairs)} pairs, both {won.count((True, True))}, only {other} {gained}, "
              f"only {base} {lost}, neither {won.count((False, False))}")
        for label, field, scale, form in (("cost", "cost_usd", 1, "${:+.2f}"),
                                          ("wall time", "agent_wall_sec", 60, "{:+.1f} min")):
            known = [y[field] - x[field] for x, y in pairs if x[field] is not None and y[field] is not None]
            if known:
                print(f"   mean {label} difference {form.format(statistics.mean(known) / scale)} ({len(known)} pairs)")
        if len(repeats) == 1:
            print(f"   exact McNemar p = {mcnemar(gained, lost):.3f}")
        else:
            print("   no p-value: repeats of one task are not independent")


def limits(rows: list[dict]) -> set[int]:
    return {row["time_limit_sec"] for row in rows if row["time_limit_sec"]}


def mcnemar(gained: int, lost: int) -> float:
    n = gained + lost
    return min(1.0, 2 * sum(math.comb(n, k) for k in range(min(gained, lost) + 1)) / 2 ** n)


if __name__ == "__main__":
    main()
