"""Offline check of the workflow C agent: real Harbor agent code around the real controller."""

import io
import shutil
import sys
import tarfile
from pathlib import Path

import pytest

from test_locked_codex_review import GLUE_CONFIG, Sandbox, run  # also checks the Harbor version

import locked_pr_pipeline
from harbor.agents.installed.base import NonZeroAgentExitCodeError
from harbor.models.agent.context import AgentContext
from locked_pr_pipeline import LockedPrPipeline

MODEL = "openai/gpt-6-astra"


def test_rehearsal_returns_the_final_patch_and_every_session(tmp_path):
    box, agent = prepared(tmp_path)
    _, context = run(box, agent=agent)
    assert "+implemented" in box.patch() and "+fixed" in box.patch()
    assert box.stages() == ["1-implement", "2-review", "3-fix", "4-review"]
    record = box.record()
    assert record["outcome"] == "ready-for-human" and record["budget_sec"] == 2940
    assert len(record["pr_pipeline_commit"]) == 40
    agent.populate_context_post_run(context)
    assert (context.n_input_tokens, context.n_output_tokens) == (4000, 400)
    assert context.cost_usd is not None
    assert (box.root / "trial/workflow/1-implement/codex.txt").exists()
    assert not [p for p in (box.root / "trial").rglob("*") if p.is_file() and b"test-login" in p.read_bytes()]
    assert not list(box.root.rglob("login.json"))
    # The stage is recorded even if its session never arrived. Then the rest is not the whole cost.
    shutil.rmtree(box.root / "trial/workflow/2-review/sessions")
    context = AgentContext()
    agent.populate_context_post_run(context)
    assert context.cost_usd is None and context.n_input_tokens == 3000


def test_time_limit_is_reported_and_keeps_the_patch(tmp_path):
    box, agent = prepared(tmp_path)
    (tmp_path / "trial/config.json").write_text('{"agent_timeout_multiplier": 2.0}')
    with pytest.raises(NonZeroAgentExitCodeError, match=r"exit 124"):
        run(box, agent=agent, limit=44)  # doubled, and then 60 seconds are reserved, as in LockedCodex
    assert "+implemented" in box.patch()
    assert box.record()["outcome"] == "timeout" and box.record()["budget_sec"] == 28


@pytest.mark.parametrize("model, config", [("openai/another-model", {}), (MODEL, {"model_reasoning_effort": "low"})])
def test_settings_that_differ_from_a_and_b_are_refused(tmp_path, model, config):
    box, agent = prepared(tmp_path, model=model, config=GLUE_CONFIG | config)
    with pytest.raises(ValueError, match="pr_pipeline_config.toml"):
        run(box, agent=agent)
    assert not (box.root / "trial/workflow").exists()


HERE = '[repos."bench/task"]'  # the controller prefers this section to [defaults]


@pytest.mark.parametrize("section, line", [
    (HERE, 'review_model = "gpt-6.3-astra"'), (HERE, 'review_effort = "low"'), (HERE, 'impl_model = "gpt-6.3-astra"'),
    (HERE, 'impl_effort = "low"'), (HERE, 'fix_model = "gpt-6.3-astra"'), (HERE, 'fix_effort = "low"'),
    (HERE, 'fix_engine = "claude"'), ("[defaults]", 'fix_model = "gpt-6.3-astra"'), ("[defaults]", 'fix_effort = "low"'),
    (HERE, "max_iterations = 0")])
def test_the_settings_of_every_role_must_match_the_job(tmp_path, monkeypatch, section, line):
    with pytest.raises(ValueError, match="pr_pipeline_config.toml"):
        checked(tmp_path, monkeypatch, SHIPPED.replace(section, f"{section}\n{line}"))


@pytest.mark.parametrize("change", [
    lambda text: text, lambda text: text.replace(HERE, f'{HERE}\nreview_model = "gpt-6-astra"\nfix_effort = "high"'),
    lambda text: text.replace(HERE, f'{HERE}\nmax_iterations = 7'),
    lambda text: text.replace('review_model = "gpt-6-astra"', 'review_model = "other"')
    .replace(HERE, f'{HERE}\nreview_model = "gpt-6-astra"')], ids=["shipped", "same", "rounds", "default-is-replaced"])
def test_settings_that_give_every_role_the_jobs_model_are_accepted(tmp_path, monkeypatch, change):
    checked(tmp_path, monkeypatch, change(SHIPPED))


def test_missing_login_is_refused(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    box, agent = prepared(tmp_path, login=False)
    with pytest.raises(ValueError, match="CODEX_AUTH_JSON_PATH"):
        run(box, agent=agent)


# --- Helpers ---


SHIPPED = locked_pr_pipeline.PIPELINE_CONFIG.read_text()


def checked(root, monkeypatch, settings):
    """Compare a job with these pipeline settings, as the agent does before it starts."""
    (root / "pr_pipeline_config.toml").write_text(settings)
    monkeypatch.setattr(locked_pr_pipeline, "PIPELINE_CONFIG", root / "pr_pipeline_config.toml")
    agent = LockedPrPipeline(logs_dir=root / "trial/agent", model_name=MODEL, config=GLUE_CONFIG, python_tarball="unused")
    agent._check_settings(agent._build_effective_config())


def prepared(root, model=MODEL, config=GLUE_CONFIG, login=True):
    import asyncio
    box = Sandbox(root)
    path = root / "subscription.json"
    path.write_text('{"tokens": {"access_token": "test-login"}}')
    agent = LockedPrPipeline(
        logs_dir=root / "trial/agent", model_name=model, config=config, rehearsal=True,
        python_tarball=str(python_tarball(root)), extra_env={"CODEX_AUTH_JSON_PATH": str(path)} if login else {})
    asyncio.run(agent.upload_pipeline(box))
    return box, agent


def python_tarball(root) -> Path:
    """Same layout as the real download, but it starts this interpreter."""
    script = f'#!/bin/sh\nexec "{sys.executable}" "$@"\n'.encode()
    entry = tarfile.TarInfo("python/bin/python3")
    entry.size, entry.mode = len(script), 0o755
    with tarfile.open(root / "python.tar.gz", "w:gz") as archive:
        archive.addfile(entry, io.BytesIO(script))
    return root / "python.tar.gz"
