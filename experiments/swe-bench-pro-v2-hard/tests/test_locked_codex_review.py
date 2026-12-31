"""Offline checks for workflow B: real Harbor agent code, bash and git; fake `codex`, no model call.

Command: see "Check the helper files" in docs/guides/swe-bench-pro-v2-hard.md.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tomllib
import types
from importlib.metadata import version
from pathlib import Path

import pytest

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# A missing dependency must fail this run. A skip would look like a passed check.
from harbor.agents.installed.base import NonZeroAgentExitCodeError  # noqa: E402
from harbor.models.agent.context import AgentContext  # noqa: E402

from locked_codex_review import LockedCodexReview  # noqa: E402

assert version("harbor") == "0.22.0", "the V2 release was checked with Harbor 0.22.0"

TASK = "Fix the {thing} in app.py"
GLUE_CONFIG = tomllib.loads((Path(__file__).resolve().parents[1] / "codex_config.toml").read_text())


@pytest.fixture
def box(tmp_path):
    return Sandbox(tmp_path)


def test_approval_ends_after_one_review(box):
    run(box, review="Looks right.\nVERDICT: APPROVE")
    assert box.stages() == ["1-implement", "2-review"]
    assert box.record()["outcome"] == "approved"
    assert "+implemented" in box.patch() and "revised" not in box.patch()


def test_requested_changes_get_exactly_one_revision(box):
    run(box, review="app.py:1 misses the empty case.\nVERDICT: CHANGES_REQUESTED")
    assert box.stages() == ["1-implement", "2-review", "3-revise"]
    assert box.record()["outcome"] == "revised"
    assert "+revised" in box.patch()
    implement, review, revise = box.prompts()
    assert implement == TASK
    assert TASK in review and TASK in revise
    assert "misses the empty case" in revise


def test_reviewer_edits_never_reach_the_patch(box):
    run(box, review="VERDICT: APPROVE", reviewer_edits=True)
    assert "+implemented" in box.patch() and "new.py" in box.patch()
    assert "reviewer" not in box.patch()


def test_reviewer_cannot_read_the_implementer_transcript(box):
    run(box, review="VERDICT: APPROVE")
    assert json.loads((box.root / "seen.jsonl").read_text().splitlines()[1]) == []


def test_missing_verdict_keeps_the_first_diff_without_a_revision(box):
    run(box, review="I could not decide.")
    assert box.stages() == ["1-implement", "2-review"]
    assert box.record()["outcome"] == "review_failed"
    assert "+implemented" in box.patch()


def test_failed_first_turn_is_not_reviewed(box):
    run(box, review="VERDICT: APPROVE", fail_implement=True)
    assert box.stages() == ["1-implement"]
    assert box.record()["outcome"] == "implement_failed"


def test_all_stages_share_one_deadline_and_timeout_keeps_the_patch(box, monkeypatch):
    # 70 s agent limit: LockedCodex reserves 60, so ten seconds remain for the whole workflow.
    monkeypatch.setattr("locked_codex_review.MIN_STAGE_SEC", 1)
    with pytest.raises(NonZeroAgentExitCodeError, match=r"exit 124"):
        run(box, review="VERDICT: APPROVE", review_sleep=20, limit=70)
    assert box.stages() == ["1-implement", "2-review"]
    assert "+implemented" in box.patch()
    assert box.record()["stages"][1]["budget_sec"] <= 10
    assert box.record()["outcome"] == "timeout"
    assert [(stage["completed"], stage.get("interrupted", False)) for stage in box.record()["stages"]] == [(True, False), (False, True)]


def test_a_crashed_session_is_not_an_interrupted_one(box):
    with pytest.raises(NonZeroAgentExitCodeError):
        run(box, review="VERDICT: APPROVE", crash_review=True)
    assert box.record()["outcome"] == "error"
    assert [(stage["completed"], stage.get("interrupted", False)) for stage in box.record()["stages"]] == [(True, False), (False, False)]


@pytest.mark.parametrize("every, agent, seconds", [(1.0, None, 2940), (1.0, 2.0, 5940), (3.0, None, 8940), (3.0, 1.0, 2940)])
def test_harbors_multiplier_sets_the_limit(box, every, agent, seconds):
    (box.root / "trial/config.json").write_text(json.dumps({"timeout_multiplier": every, "agent_timeout_multiplier": agent}))
    run(box, review="VERDICT: APPROVE")
    assert box.record()["budget_sec"] == seconds


def test_no_stage_starts_without_enough_budget(box):
    run(box, review="VERDICT: APPROVE", limit=121, implement_sleep=2)
    assert box.stages() == ["1-implement"]
    assert box.record()["outcome"] == "budget_exhausted"
    assert "+implemented" in box.patch()


def test_usage_adds_every_session(box):
    agent, context = run(box, review="Fix it.\nVERDICT: CHANGES_REQUESTED")
    agent.populate_context_post_run(context)
    assert (context.n_input_tokens, context.n_cache_tokens, context.n_output_tokens) == (3000, 1200, 300)
    # gpt-6-astra per million: 10 input, 1 cached input, 50 output.
    assert context.cost_usd == pytest.approx(3 * (600 * 10 + 400 * 1 + 100 * 50) / 1e6)


def test_killed_session_without_logs_makes_the_cost_unknown(box, monkeypatch):
    monkeypatch.setattr("locked_codex_review.MIN_STAGE_SEC", 1)
    agent = LockedCodexReview(logs_dir=box.root / "trial/agent", model_name="openai/gpt-6-astra")
    with pytest.raises(NonZeroAgentExitCodeError):
        run(box, agent=agent, review="VERDICT: APPROVE", review_sleep=20, limit=70)
    context = AgentContext()
    agent.populate_context_post_run(context)
    assert context.cost_usd is None and context.n_input_tokens == 1000


@pytest.mark.parametrize("lost", ["2-review/sessions", "2-review", "workflow.json"])
def test_a_stage_without_its_session_makes_the_cost_unknown(box, lost):
    """A lost folder must not look like a stage that never ran."""
    agent, _ = run(box, review="VERDICT: APPROVE")
    path = box.root / "trial/workflow" / lost
    shutil.rmtree(path) if path.is_dir() else path.unlink()
    context = AgentContext()
    agent.populate_context_post_run(context)
    assert context.cost_usd is None and context.n_input_tokens == (2000 if lost == "workflow.json" else 1000)


def test_unpriced_session_makes_the_total_unknown(box):
    agent, context = run(box, review="VERDICT: APPROVE", model="openai/not-a-priced-model")
    agent.populate_context_post_run(context)
    assert context.cost_usd is None and context.n_input_tokens == 2000


# --- Helpers ---


def run(box, *, model="openai/gpt-6-astra", limit=None, agent=None, **behaviour):
    (box.root / "behaviour.json").write_text(json.dumps(behaviour))
    agent = agent or LockedCodexReview(logs_dir=box.root / "trial/agent", model_name=model)
    if limit:
        agent._timeout_sec = limit
    context = AgentContext()
    asyncio.run(agent.run(TASK, box, context))
    return agent, context


class Sandbox:
    """The four environment calls the agent makes, run by local bash on remapped paths."""

    default_user = None

    def __init__(self, root):
        self.root = root
        for name in ("app", "logs/agent", "bin", "tmp", "home", "trial/agent"):
            (root / name).mkdir(parents=True)
        codex = root / "bin/codex"
        codex.write_text(f"#!{sys.executable}\nROOT = {str(root)!r}\n" + FAKE_CODEX)
        codex.chmod(0o755)
        (root / "app/app.py").write_text("original\n")
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "base"]):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                           cwd=root / "app", check=True)

    def local(self, text):
        for name in ("/logs/agent", "/tmp/codex", "/tmp/workflow", "/tmp/python", "/installed-agent", "/app"):
            text = text.replace(name, str(self.root) + name)
        return text

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
        done = subprocess.run(
            ["bash", "-c", self.local(command)], capture_output=True, text=True,
            env={"PATH": f"{self.root}/bin:{os.environ['PATH']}", "HOME": str(self.root / "home"),
                 **{k: self.local(v) for k, v in (env or {}).items()}})
        return types.SimpleNamespace(stdout=done.stdout, stderr=done.stderr, return_code=done.returncode)

    async def upload_file(self, source_path, target_path):
        shutil.copy(source_path, self.local(str(target_path)))

    async def download_file(self, source_path, target_path):
        shutil.copy(self.local(source_path), target_path)

    async def download_dir(self, source_dir, target_dir):
        shutil.copytree(self.local(source_dir), target_dir, dirs_exist_ok=True)

    def record(self):
        return json.loads((self.root / "trial/workflow/workflow.json").read_text())

    def stages(self):
        return [stage["stage"] for stage in self.record()["stages"]]

    def patch(self):
        return (self.root / "logs/agent/model.patch").read_text()

    def prompts(self):
        return [json.loads(line) for line in (self.root / "prompts.jsonl").read_text().splitlines()]


FAKE_CODEX = r'''
import json, os, pathlib, sys, time
root = pathlib.Path(ROOT)
how = json.loads((root / "behaviour.json").read_text())
prompt = sys.stdin.read() if sys.argv[-1] == "-" else sys.argv[-1]
with (root / "prompts.jsonl").open("a") as log:
    log.write(json.dumps(prompt) + "\n")
turn = len((root / "prompts.jsonl").read_text().splitlines())
logs = root / "logs/agent"
with (root / "seen.jsonl").open("a") as log:
    log.write(json.dumps([str(p) for p in logs.rglob("*") if p.is_file() and p.stat().st_size]) + "\n")
model = sys.argv[sys.argv.index("--model") + 1]
app = root / "app"
message = "done"
if turn == 1:
    time.sleep(how.get("implement_sleep", 0))
    (app / "app.py").write_text("implemented\n")
    (app / "new.py").write_text("created\n")
elif turn == 2:
    message = how["review"]
    if how.get("reviewer_edits"):
        (app / "app.py").write_text("reviewer\n")
        (app / "reviewer.txt").write_text("reviewer\n")
        (app / "new.py").unlink()
    time.sleep(how.get("review_sleep", 0))
    if how.get("crash_review"):
        os.kill(os.getppid(), 9)  # the shell that runs Codex
else:
    (app / "app.py").write_text("revised\n")
usage = {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 100, "total_tokens": 1100}
session = pathlib.Path(os.environ["CODEX_HOME"]) / "sessions/2026/01/01"
session.mkdir(parents=True)
stamp = "2026-01-01T00:00:00Z"
(session / f"rollout-{turn}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in [
    {"timestamp": stamp, "type": "session_meta", "payload": {"id": f"s{turn}", "cli_version": "0.155.1"}},
    {"timestamp": stamp, "type": "turn_context", "payload": {"model": model}},
    {"timestamp": stamp, "type": "response_item", "payload": {"type": "message", "role": "assistant",
        "content": [{"type": "output_text", "text": message}]}},
    {"timestamp": stamp, "type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": usage, "last_token_usage": usage}}}]))
if turn == 1 and how.get("fail_implement"):
    print(json.dumps({"type": "turn.failed", "error": {"message": "quota"}}))
    sys.exit(1)
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": message}}))
print(json.dumps({"type": "turn.completed", "usage": usage}))
'''
