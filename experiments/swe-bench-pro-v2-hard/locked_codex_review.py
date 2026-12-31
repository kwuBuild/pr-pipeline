"""Workflow B: standalone Codex, one fresh review, then at most one revision.

A Harbor agent that keeps the official locked runner around it. ``LockedCodex``
still installs the pinned CLI, wraps each ``codex exec`` in an in-sandbox
timeout and captures ``model.patch``. This module only replaces the single
``codex exec`` between those steps with up to three, under one shared deadline.

Needs the official ``v2/tooling`` directory on PYTHONPATH. See
docs/guides/swe-bench-pro-v2-hard.md for the commands.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import time
from pathlib import Path

from harbor.agents.installed.codex import Codex
from locked_codex import LockedCodex

from time_limit import OFFICIAL_SEC, own_limit

MIN_STAGE_SEC = 60

REVIEW = """\
You are an independent reviewer. Another engineer attempted the task below in
this repository. Their work is the uncommitted change in the working tree:
inspect it with `git status` and `git diff HEAD`, and read new files directly.
Judge whether the change fully and correctly satisfies the task without breaking
existing behaviour. You can run the repository's existing tests. Do not fix
anything; edits you make are discarded.

Report each concrete defect with its file, line and consequence. Then end with
exactly one of these lines:
VERDICT: APPROVE
VERDICT: CHANGES_REQUESTED

<task>
{task}
</task>
"""

REVISE = """\
Another engineer attempted the task below in this repository. Their work is the
uncommitted change in the working tree. An independent reviewer reported the
findings that follow it. Check each finding against the code and the task, fix
the ones that are correct, and run the relevant existing tests. Leave the result
uncommitted in the working tree.

<task>
{task}
</task>

<review>
{review}
</review>
"""

_REPO = 'cd "$(git -C /app rev-parse --show-toplevel 2>/dev/null || git -C /testbed rev-parse --show-toplevel)" && '
_SNAPSHOT = _REPO + (
    'export GIT_INDEX_FILE=/tmp/workflow-b.index && cp "$(git rev-parse --absolute-git-dir)/index" "$GIT_INDEX_FILE" '
    "&& git add -A && git write-tree && git rev-parse HEAD")
# Ignored files (build output, dependencies) stay as the reviewer left them; they are never part of the patch.
_RESTORE = _REPO + (
    "git update-ref --no-deref HEAD {head} && git read-tree {tree} && git checkout-index -qaf "
    "&& git clean -fdq && git reset -q")


class _ReviewedCodex(Codex):
    """Replaces Codex.run; LockedCodex.run calls it and then captures the patch."""

    async def run(self, instruction, environment, context) -> None:
        budget = self._budget()
        self._deadline = time.monotonic() + budget
        record = self._record = {"workflow": "B", "budget_sec": budget, "outcome": "error", "stages": []}
        self._workflow_dir.mkdir(parents=True, exist_ok=True)
        try:
            record["outcome"] = await self._run_workflow(instruction, environment, context)
        except BaseException:
            if any(stage.get("interrupted") for stage in record["stages"]):
                record["outcome"] = "timeout"
            raise
        finally:
            record["wall_sec"] = round(budget - (self._deadline - time.monotonic()), 1)
            (self._workflow_dir / "workflow.json").write_text(json.dumps(record, indent=1) + "\n")

    async def _run_workflow(self, task, environment, context) -> str:
        completed, _ = await self._stage("1-implement", task, environment, context)
        if not completed:
            return "implement_failed"
        if self._remaining() < MIN_STAGE_SEC:
            return "budget_exhausted"

        tree, head = (await self._sandbox(environment, _SNAPSHOT)).split()
        try:
            completed, review = await self._stage("2-review", REVIEW.format(task=task), environment, context)
        finally:
            await self._sandbox(environment, _RESTORE.format(tree=tree, head=head))
        verdict = (review.strip().splitlines() or [""])[-1].strip()
        if not completed or verdict not in ("VERDICT: APPROVE", "VERDICT: CHANGES_REQUESTED"):
            return "review_failed"
        if verdict == "VERDICT: APPROVE":
            return "approved"
        if self._remaining() < MIN_STAGE_SEC:
            return "budget_exhausted"

        completed, _ = await self._stage(
            "3-revise", REVISE.format(task=task, review=review), environment, context)
        return "revised" if completed else "revise_failed"

    async def _stage(self, name, prompt, environment, context) -> tuple[bool, str]:
        """Run one fresh Codex session, then move its logs out of the sandbox."""
        limit = self._remaining()
        entry = {"stage": name, "budget_sec": limit, "completed": False}
        self._record["stages"].append(entry)
        self._timeout_sec = limit + 60  # LockedCodex.exec_as_agent subtracts 60
        started = time.monotonic()
        try:
            await Codex.run(self, prompt, environment, context)
        except BaseException as error:  # also when Harbor cancels the trial
            entry |= {"error": type(error).__name__, "interrupted": self._remaining() <= 0}
            raise
        finally:
            entry["wall_sec"] = round(time.monotonic() - started, 1)
            # The next session must not see this transcript, and Codex.run
            # replaces /logs/agent/sessions on every call.
            archive = self._workflow_dir / name
            archive.mkdir(exist_ok=True)
            # A killed session can leave neither; that must not hide its error.
            await self._sandbox(environment, "mkdir -p /logs/agent/sessions && touch /logs/agent/codex.txt")
            await environment.download_file("/logs/agent/codex.txt", archive / "codex.txt")
            await environment.download_dir("/logs/agent/sessions", archive / "sessions")
            await self._sandbox(environment, "rm -rf /logs/agent/sessions /logs/agent/codex.txt")
        entry["completed"], message = read_turn(archive / "codex.txt")
        return entry["completed"], message

    def populate_context_post_run(self, context) -> None:
        """Add up all sessions. Harbor's own version reads only the latest one."""
        # A stage counts if the record or a folder names it, because an interrupted export can lose either.
        stages = {folder.name for folder in self._workflow_dir.glob("*") if re.match(r"\d+-", folder.name)}
        metrics = []
        try:
            stages |= {stage["stage"] for stage in json.loads((self._workflow_dir / "workflow.json").read_text())["stages"]}
        except (OSError, ValueError):  # without the record, more stages could be missing
            metrics.append(None)
        for stage in sorted(stages):
            sessions = sorted((self._workflow_dir / stage / "sessions").rglob("*.jsonl"))
            if not sessions:
                metrics.append(None)
            for session in sessions:
                with tempfile.TemporaryDirectory() as alone:
                    shutil.copy(session, alone)
                    trajectory = self._convert_events_to_trajectory(Path(alone))
                metrics.append(trajectory.final_metrics if trajectory else None)
        known = [m for m in metrics if m]
        context.n_input_tokens = sum(m.total_prompt_tokens or 0 for m in known)
        context.n_cache_tokens = sum(m.total_cached_tokens or 0 for m in known)
        context.n_output_tokens = sum(m.total_completion_tokens or 0 for m in known)
        costs = [m.total_cost_usd if m else None for m in metrics]
        # One unpriced or missing session makes the total unknown, not smaller.
        context.cost_usd = sum(costs) if costs and None not in costs else None

    @property
    def _workflow_dir(self) -> Path:
        # Beside the agent log directory, which the Docker backend mounts into the sandbox.
        return self.logs_dir.parent / "workflow"

    def _budget(self) -> int:
        """The seconds that LockedCodex gives a single `codex exec`, times Harbor's --agent-timeout-multiplier.

        Harbor applies the multiplier only to its own outer limit and does not
        tell the agent. LockedCodex, and so workflow A, always keeps the official limit.
        """
        path = self.logs_dir.parent / "config.json"  # Harbor writes it before the agent starts
        settings = json.loads(path.read_text()) if path.exists() else {}
        return own_limit(settings, getattr(self, "_timeout_sec", None) or OFFICIAL_SEC)

    def _remaining(self) -> int:
        return int(self._deadline - time.monotonic())

    @staticmethod
    async def _sandbox(environment, command: str) -> str:
        result = await environment.exec(command=command, user="root", timeout_sec=120)
        if result.return_code != 0:
            raise RuntimeError(f"sandbox step failed: {(result.stderr or '')[-500:]}")
        return result.stdout or ""


class LockedCodexReview(LockedCodex, _ReviewedCodex):
    @staticmethod
    def name() -> str:
        return "codex-locked-review"


def read_turn(path: Path) -> tuple[bool, str]:
    """Return whether the last turn completed, and the last agent message.

    The runner pipes Codex through ``tee``, so a failed turn can still exit 0.
    """
    completed, message = False, ""
    for line in path.read_text(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind, item = event.get("type"), event.get("item")
        if kind == "turn.completed":
            completed = True
        elif kind in ("turn.started", "turn.failed"):
            completed = False
        elif kind == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
            message = str(item.get("text") or "")
    return completed, message
