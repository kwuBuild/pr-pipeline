"""Workflow C: the full pr-pipeline controller, with GitHub simulated in the sandbox.

A Harbor agent that keeps the official locked runner around it. ``LockedCodex``
still installs the pinned CLI and captures ``model.patch``. Between those steps
this module runs ``validation/pipeline_trial.py`` under the time limit of
workflows A and B, instead of a single ``codex exec``.

Options (``--ak``): ``python_tarball``, a standalone Python 3.11+ for the sandbox,
because many task images have none; ``rehearsal=true``, which replaces the model
with a script and costs nothing.

Needs the official ``v2/tooling`` directory on PYTHONPATH. See
docs/guides/swe-bench-pro-v2-hard.md for the commands.
"""

from __future__ import annotations

import json
import subprocess
import tarfile
import tempfile
from pathlib import Path

import toml
from locked_codex import LockedCodex

from locked_codex_review import _ReviewedCodex
from pipeline_settings import CHECKOUT, PIPELINE_CONFIG, effective

DRIVER = [CHECKOUT / "validation" / name for name in ("pipeline_trial.py", "github_mock.py", "rehearsal_codex.py")]
BOX = "/installed-agent/workflow-c"


class _PipelineCodex(_ReviewedCodex):
    """Replaces Codex.run; LockedCodex.run calls it and then captures the patch."""

    def __init__(self, *args, python_tarball: str, rehearsal: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self._python_tarball, self._rehearsal = Path(python_tarball).expanduser(), rehearsal

    async def upload_pipeline(self, environment) -> None:
        with tempfile.TemporaryDirectory() as folder:
            bundle = Path(folder) / "bundle.tar.gz"
            with tarfile.open(bundle, "w:gz") as archive:
                for path in (CHECKOUT / "skills", *DRIVER, PIPELINE_CONFIG):
                    archive.add(path, path.name, filter=shipped)
            await environment.upload_file(bundle, "/tmp/workflow-c.tar.gz")
        await environment.upload_file(self._python_tarball, "/tmp/python.tar.gz")
        await self._sandbox(environment, (
            f"mkdir -p {BOX} && tar xzf /tmp/workflow-c.tar.gz -C {BOX} && tar xzf /tmp/python.tar.gz -C {BOX} "
            "&& rm /tmp/workflow-c.tar.gz /tmp/python.tar.gz "
            f"&& {BOX}/python/bin/python3 -I -c 'import sys; assert sys.version_info >= (3, 11)' && git --version"))

    async def run(self, instruction, environment, context) -> None:
        config = self._build_effective_config()
        self._check_settings(config)
        login = self._login()
        budget = self._budget()
        with tempfile.TemporaryDirectory() as folder:
            for name, content in (("task.md", instruction), ("codex.toml", toml.dumps(config)), ("login.json", login)):
                (Path(folder) / name).write_text(content)
                await environment.upload_file(Path(folder) / name, f"{BOX}/{name}")
        codex = f"{BOX}/rehearsal_codex.py" if self._rehearsal else '"$(command -v codex)"'
        try:
            await self.exec_as_agent(environment, command=(
                # Workflows A and B load nvm too, so every workflow sees the same Node.
                "if [ -s ~/.nvm/nvm.sh ]; then . ~/.nvm/nvm.sh; fi; "
                "repo=$(git -C /app rev-parse --show-toplevel 2>/dev/null || git -C /testbed rev-parse --show-toplevel); "
                f"timeout -k 30 {budget} {BOX}/python/bin/python3 -I {BOX}/pipeline_trial.py run --root {BOX}/run "
                f'--repo "$repo" --task {BOX}/task.md --skills {BOX}/skills --config {BOX}/pr_pipeline_config.toml '
                f"--codex-config {BOX}/codex.toml --login {BOX}/login.json --codex {codex}"))
        finally:
            self._workflow_dir.mkdir(parents=True, exist_ok=True)
            await self._sandbox(environment, f"rm -f {BOX}/login.json {BOX}/run/auth.json && mkdir -p {BOX}/run/out")
            await environment.download_dir(f"{BOX}/run/out", self._workflow_dir)
            path = self._workflow_dir / "workflow.json"
            record = json.loads(path.read_text()) if path.exists() else {"workflow": "C", "outcome": "error", "stages": []}
            record |= {"budget_sec": budget, "rehearsal": self._rehearsal, **pipeline_version()}
            path.write_text(json.dumps(record, indent=1) + "\n")

    def _check_settings(self, config: dict) -> None:
        """Refuse a run whose model or effort would differ from the job's command line."""
        found = effective(PIPELINE_CONFIG)
        wanted = ("codex", (self.model_name or "").split("/")[-1], config.get("model_reasoning_effort"))
        for role, uses in (("the implementer", (found.impl_engine, found.model, found.effort)),
                           ("the fixer", (found.fix_engine, found.fix_model, found.fix_effort)),
                           ("the reviewer", ("codex", found.review_model, found.review_effort))):
            if uses != wanted:
                raise ValueError(f"{PIPELINE_CONFIG.name} gives {role} {uses}, but the job uses {wanted}")

    def _login(self) -> str:
        """The same login that Harbor gives workflows A and B."""
        if path := self._resolve_auth_json_path():
            return path.read_text()
        if key := self.model_connection.api_key:
            return json.dumps({"OPENAI_API_KEY": key})
        raise ValueError("workflow C needs a login: set CODEX_AUTH_JSON_PATH")


class LockedPrPipeline(LockedCodex, _PipelineCodex):
    @staticmethod
    def name() -> str:
        return "codex-locked-pr-pipeline"

    async def install(self, environment) -> None:
        await super().install(environment)
        await self.upload_pipeline(environment)


def shipped(entry: tarfile.TarInfo) -> tarfile.TarInfo | None:
    name = Path(entry.name).name
    if name == "__pycache__" or name.startswith(("test_", "conftest")):
        return None
    entry.uid = entry.gid = 0
    entry.uname = entry.gname = "root"
    return entry


def pipeline_version() -> dict:
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(CHECKOUT), *args], capture_output=True, text=True, check=True).stdout.strip()
    return {"pr_pipeline_commit": git("rev-parse", "HEAD"),
            "pr_pipeline_modified": bool(git("status", "--porcelain", "--", "skills"))}
